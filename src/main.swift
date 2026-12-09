// pastecheck — 硅脂均匀度测试(Apple M5 Pro / M5 Max;只在 Mac Studio M5 Max / Mac17,14 上验证过)
//
// 分别加载 Super 簇、M 簇、全部 CPU、GPU,按 SMC 的 1 Hz 刷新节拍记录所有温度传感器;
// 负载由采样线程在刷新节拍上起停(每次起停的节拍和时刻记在 frames.csv)。结论交给 analyze.py。
//
// `--check` 只检查环境(拓扑、SMC、能耗计数器、风扇控制、numpy)并写出传感器清单,不加任何负载。
//
// 安全:启动时和测试中每秒检查一次游戏(LeagueofLegends / MoSim,按进程名,不起子进程);
// 任一 CPU 核心或 GPU 探头 >98 °C、或 TVD* 热点估计 >97 °C,采样线程当场停负载并结束测试;
// 正常结束、Ctrl-C、SIGTERM/SIGHUP/SIGQUIT、超温中止都会停掉 CPU/GPU 负载、把风扇交回原来的设置
// (通过 fanctld 的控制文件);SIGPIPE 被忽略。kill -9、程序崩溃、死机或重启时来不及恢复:fanctld 开机后
// 会照控制文件继续维持设定转速,要手动运行 `fanctl auto`(fanctld 的 100 °C 保护照常有效)。
import Foundation
import Metal

setvbuf(stdout, nil, _IOLBF, 0)
// The orchestrator must never be starved by the burner threads (they run one QoS class lower).
pthread_set_qos_class_self_np(QOS_CLASS_USER_INTERACTIVE, 0)

// MARK: - options

struct Options {
    var reps = 3
    var load = 15, cool = 15, base = 6, settleMax = 45, settleMin = 6
    var fan = "2000"  // rpm, "auto" or "keep" (leave the fans alone)
    var phases = ["S6", "S6M", "ALL", "GPU"]
    var out: String?
    var analyze = true
    var openReport = true
    var check = false
}

func usage() -> Never {
    print("""
    用法: pastecheck [选项]
      --reps N          每个阶段重复几轮(默认 3)
      --load S          每次加载秒数(默认 15)
      --cool S          停负载后记录的冷却秒数(默认 15)
      --base S          加载前记录的基线秒数(默认 6)
      --settle-max S    阶段之间等温度稳定的上限秒数(默认 45)
      --fan RPM|auto|keep  测试期间风扇转速(默认 2000,结束后恢复原设置;keep = 不动风扇)
      --phases A,B,..   阶段:S6 S6M ALL GPU(默认),另有 Mbg(一个 M 簇低频,只用于对传感器)
      --smoke           冒烟测试:1 轮、每段几秒
      --out DIR         输出目录(默认 runs/<时间>)
      --no-analyze      跑完不自动生成报告
      --no-open         生成报告但不自动用 Safari 打开
      --check           只检查这台 Mac 能不能测(不加负载),并把传感器和能耗通道清单写进 runs/
    """)
    exit(2)
}

// The IOReport CPU energy counters only advance while a root powermetrics samples cpu_power (measured on
// Mac17,14 / macOS 27.2). fanctl's fanctld runs exactly this command; anyone else can run it by hand.
let powermetricsHint = """
CPU 能耗计数器不走:在这台机器上(macOS 27.2)它们只在有 root 权限的 powermetrics 采样 CPU 功耗时才更新。
在另一个终端窗口运行下面这行,让它一直开着,然后重新开始(装了 fanctl 的话,它的 fanctld 会代劳):
    sudo powermetrics --samplers cpu_power -i 1000 -o /dev/null
"""

var opt = Options()
do {
    var a = Array(CommandLine.arguments.dropFirst())
    func next() -> String { if a.isEmpty { usage() }; return a.removeFirst() }
    func int() -> Int { guard let v = Int(next()), v >= 0 else { usage() }; return v }
    while !a.isEmpty {
        switch a.removeFirst() {
        case "--reps": opt.reps = max(1, int())
        case "--load": opt.load = max(6, int())
        case "--cool": opt.cool = max(6, int())
        case "--base": opt.base = max(2, int())
        case "--settle-max": opt.settleMax = int()
        case "--fan": opt.fan = next()
        case "--phases": opt.phases = next().split(separator: ",").map(String.init)
        case "--smoke": opt.reps = 1; opt.load = 6; opt.cool = 6; opt.base = 3; opt.settleMax = 8; opt.settleMin = 3
        case "--out": opt.out = next()
        case "--no-analyze": opt.analyze = false
        case "--no-open": opt.openReport = false
        case "--check": opt.check = true
        default: usage()
        }
    }
    if opt.fan != "auto" && opt.fan != "keep" {
        guard let rpm = Int(opt.fan), (1000...6000).contains(rpm) else { print("--fan 要在 1000–6000 转之间(或 auto / keep)"); exit(2) }
    }
}

// MARK: - topology and phases

var cpuType = [CChar](repeating: 0, count: Int(PC_MAX_CPUS))
var cpuCluster = [Int32](repeating: -1, count: Int(PC_MAX_CPUS))
let ncpu = Int(pc_cpu_map(&cpuType, &cpuCluster))
let superCPUs = (0..<ncpu).filter { cpuType[$0] == CChar(UInt8(ascii: "P")) }
let mClusterIDs = Array(Set((0..<ncpu).filter { cpuType[$0] == CChar(UInt8(ascii: "M")) }.map { Int(cpuCluster[$0]) })).sorted()
func cpus(ofCluster id: Int) -> [Int] { (0..<ncpu).filter { Int(cpuCluster[$0]) == id } }

func sysctlString(_ name: String) -> String {
    var n = 0
    guard sysctlbyname(name, nil, &n, nil, 0) == 0, n > 0 else { return "" }
    var buf = [CChar](repeating: 0, count: n)
    guard sysctlbyname(name, &buf, &n, nil, 0) == 0 else { return "" }
    return String(cString: buf)
}
let chipName = sysctlString("machdep.cpu.brand_string")
let modelID = sysctlString("hw.model")
// "M×6 + M×6 + P×6" on Mac17,14: one entry per cluster, in cluster-ID order; the letter is the IODeviceTree cluster type.
let clusterIDs = Array(Set((0..<ncpu).map { Int(cpuCluster[$0]) })).sorted()
let topologyText = clusterIDs.map { id -> String in
    let cs = cpus(ofCluster: id)
    let t = cs.first.map { String(UnicodeScalar(UInt8(bitPattern: cpuType[$0]))) } ?? "?"
    return "\(t)×\(cs.count)"
}.joined(separator: " + ")
// Supported: one Super ("P") cluster and two identical M clusters, as on M5 Pro / M5 Max. Everything the
// analysis compares (the mirrored M clusters, the GPU partitions, the Super cores) assumes this layout.
let topologyOK = !superCPUs.isEmpty && Set(superCPUs.map { cpuCluster[$0] }).count == 1 && mClusterIDs.count == 2 &&
    cpus(ofCluster: mClusterIDs[0]).count == cpus(ofCluster: mClusterIDs[1]).count
if !topologyOK && !opt.check {
    print("""
    这台 Mac 是 \(chipName.isEmpty ? modelID : chipName),CPU 拓扑 \(topologyText)。
    pastecheck 目前只支持 M5 Pro / M5 Max 这种「1 个 Super 簇 + 2 个相同的 M 簇」的 CPU(只在 M5 Max 上验证过):
    测试靠「本该一样的地方互相对照」(两个相同的 M 簇、GPU 的分区、6 个 Super 核),别的芯片的传感器和能耗通道也不一样。
    运行 `./build/pastecheck --check` 会把这台 Mac 的传感器和能耗通道清单写进 runs/(不加任何负载),欢迎贴到 GitHub issue 帮忙适配。
    """)
    exit(1)
}
let superID = topologyOK ? Int(cpuCluster[superCPUs[0]]) : -1
let m0 = topologyOK ? mClusterIDs[0] : -2, m1 = topologyOK ? mClusterIDs[1] : -3
func clusterName(_ id: Int) -> String { id == superID ? "Super" : id == m0 ? "M0" : id == m1 ? "M1" : "C\(id)" }

struct PhaseDef {
    let name: String, label: String
    let threads: Int, qos: qos_class_t, gpu: Bool
    let expect: [Int]  // clusters that should be busy
}
let phaseDefs: [String: PhaseDef] = [
    "S6": PhaseDef(name: "S6", label: "\(superCPUs.count) 线程 → Super 簇", threads: superCPUs.count,
                   qos: QOS_CLASS_USER_INITIATED, gpu: false, expect: [superID]),
    // 12 threads fill the Super cluster and then ONE M cluster; which one the scheduler picks varies
    // (M0 and M1 both seen), which is useful: over several reps each mirrored M cluster gets loaded alone.
    "S6M": PhaseDef(name: "S6M", label: "\(superCPUs.count + cpus(ofCluster: m0).count) 线程 → Super + 一个 M 簇",
                    threads: superCPUs.count + cpus(ofCluster: m0).count, qos: QOS_CLASS_USER_INITIATED, gpu: false,
                    expect: [superID, -1]),
    "ALL": PhaseDef(name: "ALL", label: "\(ncpu) 线程 → 全部 CPU", threads: ncpu, qos: QOS_CLASS_USER_INITIATED,
                    gpu: false, expect: [superID, m0, m1]),
    // Background QoS lands on ONE M cluster at a low clock; which one varies (M1 in the first probe, M0 in
    // the first smoke run), so the analysis reads the loaded cluster from the energy counters.
    "Mbg": PhaseDef(name: "Mbg", label: "\(cpus(ofCluster: m1).count) 线程 background → 一个 M 簇(降频)",
                    threads: cpus(ofCluster: m1).count, qos: QOS_CLASS_BACKGROUND, gpu: false, expect: [-1]),
    "GPU": PhaseDef(name: "GPU", label: "Metal FMA 内核 → 全部 GPU 核", threads: 0, qos: QOS_CLASS_DEFAULT, gpu: true,
                    expect: []),
]
let plan: [PhaseDef] = opt.phases.map { n in
    guard let p = phaseDefs[n] else { print("未知阶段 \(n)(可选:S6 S6M ALL GPU Mbg)"); exit(2) }
    return p
}

// MARK: - games

func gamesRunning() -> String? {
    var buf = [CChar](repeating: 0, count: 1024)
    return pc_games_running(&buf, Int32(buf.count)) > 0 ? String(cString: buf) : nil
}

// MARK: - fans (through fanctld's control file; restored on every exit path)

final class FanPin {
    private(set) var control: String?
    private(set) var previous = "auto"
    private(set) var pinned: String?

    init() {
        let status = "/var/run/fanctl.status"
        guard let attrs = try? FileManager.default.attributesOfItem(atPath: status),
              let mtime = attrs[.modificationDate] as? Date, Date().timeIntervalSince(mtime) < 15,
              let text = try? String(contentsOfFile: status, encoding: .utf8) else { return }
        for line in text.split(separator: "\n") where line.hasPrefix("control=") {
            control = String(line.dropFirst("control=".count))
        }
    }

    private func token() -> String? {
        guard let c = control, let s = try? String(contentsOfFile: c, encoding: .utf8) else { return nil }
        return s.split(whereSeparator: { $0 == " " || $0 == "\n" || $0 == "\t" || $0 == "\r" }).first.map(String.init)
    }

    private func write(_ setting: String) -> Bool {
        guard let c = control else { return false }
        do { try (setting + "\n").write(toFile: c, atomically: true, encoding: .utf8); return true } catch { return false }
    }

    func pin(_ setting: String) -> Bool {
        guard control != nil else { return false }
        previous = token() ?? "auto"
        guard write(setting) else { return false }
        pinned = setting
        return true
    }

    // Only hands back if nobody else (StatMenu, `fanctl set`) changed the setting meanwhile.
    func restore() {
        guard let p = pinned else { return }
        pinned = nil
        if token() == p { _ = write(previous) }
    }
}

var fanPin: FanPin?

// MARK: - GPU load

final class GPUBurner {
    let device: MTLDevice
    private let queue: MTLCommandQueue
    private let pso: MTLComputePipelineState
    private let out: MTLBuffer
    private let nthreads = 32 * 4096
    private(set) var iters: UInt32 = 1024
    private(set) var dispatchMS = 0.0
    // Modes: 0 off, 1 keep-alive (a tiny all-core dispatch every 8 ms so the GPU stays powered: when it is
    // power-gated the SMC reports one shared value per GPU partition instead of 84 live probes), 2 full load.
    private let cond = NSCondition()
    private var mode = 0, parked = true, exiting = false
    private let depth = 2  // full-load command buffers in flight: a stop takes effect within ~12 ms
    private let inflight = DispatchSemaphore(value: 2)
    private var feeder: Thread?
    init?() {
        guard let d = MTLCreateSystemDefaultDevice(), let q = d.makeCommandQueue() else { return nil }
        let src = """
        #include <metal_stdlib>
        using namespace metal;
        // Eight independent FMA chains per thread; a = a*m + c converges to 1.0 (no denormals/infs).
        kernel void burn(device float4 *out [[buffer(0)]], constant uint &iters [[buffer(1)]],
                         uint gid [[thread_position_in_grid]]) {
            const float4 m = float4(0.9999f), c = float4(1e-4f);
            float4 a0 = float4(0.1f + float(gid & 1023) * 1e-6f), a1 = a0 + 0.01f, a2 = a0 + 0.02f, a3 = a0 + 0.03f;
            float4 a4 = a0 + 0.04f, a5 = a0 + 0.05f, a6 = a0 + 0.06f, a7 = a0 + 0.07f;
            for (uint i = 0; i < iters; i++) {
                a0 = fma(a0, m, c); a1 = fma(a1, m, c); a2 = fma(a2, m, c); a3 = fma(a3, m, c);
                a4 = fma(a4, m, c); a5 = fma(a5, m, c); a6 = fma(a6, m, c); a7 = fma(a7, m, c);
            }
            out[gid] = a0 + a1 + a2 + a3 + a4 + a5 + a6 + a7;
        }
        """
        guard let lib = try? d.makeLibrary(source: src, options: nil), let fn = lib.makeFunction(name: "burn"),
              let p = try? d.makeComputePipelineState(function: fn),
              let o = d.makeBuffer(length: 32 * 4096 * 16, options: .storageModePrivate) else { return nil }
        device = d; queue = q; pso = p; out = o
    }

    private func encode(wait: Bool, small: Bool = false) -> Double {
        guard let cb = queue.makeCommandBuffer(), let enc = cb.makeComputeCommandEncoder() else { return 0 }
        enc.setComputePipelineState(pso)
        enc.setBuffer(out, offset: 0, index: 0)
        var it = small ? 32 : iters
        enc.setBytes(&it, length: 4, index: 1)
        let tg = min(pso.maxTotalThreadsPerThreadgroup, 256)
        enc.dispatchThreads(MTLSize(width: small ? 64 * tg : nthreads, height: 1, depth: 1),
                            threadsPerThreadgroup: MTLSize(width: tg, height: 1, depth: 1))
        enc.endEncoding()
        if wait {
            cb.commit()
            cb.waitUntilCompleted()
            return (cb.gpuEndTime - cb.gpuStartTime) * 1000
        }
        let sem = inflight
        cb.addCompletedHandler { _ in sem.signal() }
        cb.commit()
        return 0
    }

    // Sizes one dispatch to ~6 ms so that stopping takes effect within a few ms.
    func calibrate() {
        iters = 256
        _ = encode(wait: true)
        let ms = encode(wait: true)
        if ms > 0 { iters = UInt32(max(64.0, min(1048576.0, Double(iters) * 6.0 / ms))) }
        dispatchMS = encode(wait: true)
    }

    func prepare() {
        guard feeder == nil else { return }
        let t = Thread { [self] in
            cond.lock()
            while true {
                while mode == 0 && !exiting { parked = true; cond.broadcast(); cond.wait() }
                if exiting { break }
                parked = false
                let m = mode
                cond.unlock()
                if m == 2 {
                    inflight.wait()
                    _ = encode(wait: false)  // the completion handler signals `inflight`
                } else {
                    _ = encode(wait: true, small: true)
                    usleep(8000)
                }
                cond.lock()
                if mode != 2 && m == 2 || mode == 0 {
                    cond.unlock()
                    for _ in 0..<depth { inflight.wait() }  // let queued full-load buffers finish
                    for _ in 0..<depth { inflight.signal() }
                    cond.lock()
                }
            }
            parked = true
            cond.broadcast()
            cond.unlock()
        }
        t.qualityOfService = .userInteractive
        t.start()
        feeder = t
    }

    func setMode(_ m: Int) {
        cond.lock()
        mode = m
        if m != 0 { parked = false }
        cond.broadcast()
        cond.unlock()
    }

    // Waits until the feeder is parked with nothing left on the GPU (after setMode(0)).
    @discardableResult func waitParked(timeout: Double = 3) -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        cond.lock()
        while !parked && cond.wait(until: deadline) {}
        let p = parked
        cond.unlock()
        return p
    }
}

var gpuBurner: GPUBurner?
var gpuStarted = false
// Called by the sampler thread exactly at the SMC tick: full load on, then back to keep-alive.
let gpuStartCB: @convention(c) () -> Void = { gpuBurner?.setMode(2) }
let gpuStopCB: @convention(c) () -> Void = { gpuBurner?.setMode(1) }
let cpuGoCB: @convention(c) () -> Void = { pc_burn_go() }
let cpuPauseCB: @convention(c) () -> Void = { pc_burn_pause() }

func stopAllLoads() {
    sp_cancel()  // drop a pending switch and wait for one the sampler is running right now
    pc_burn_teardown()
    if gpuStarted {
        gpuBurner?.setMode(0)
        gpuBurner?.waitParked()
        gpuStarted = false
    }
}

// MARK: - run directory

let fmt = DateFormatter()
fmt.locale = Locale(identifier: "en_US_POSIX")
fmt.dateFormat = "yyyyMMdd-HHmmss"
let projectDir = URL(fileURLWithPath: CommandLine.arguments[0]).resolvingSymlinksInPath()
    .deletingLastPathComponent().deletingLastPathComponent()  // build/pastecheck -> project root
let runDir = opt.out ?? projectDir.appendingPathComponent(
    "runs/\(fmt.string(from: Date()))\(opt.check ? "-check" : opt.load <= 6 ? "-smoke" : "")").path
try? FileManager.default.createDirectory(atPath: runDir, withIntermediateDirectories: true)

func writeJSON(_ obj: Any, _ name: String) {
    if let d = try? JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted, .sortedKeys]) {
        try? d.write(to: URL(fileURLWithPath: runDir).appendingPathComponent(name))
    }
}

// The python3 first on PATH may lack numpy (analyze.py then exits 3); fall back to common installs.
let pythonCandidates: [[String]] = {
    let home = FileManager.default.homeDirectoryForCurrentUser.path
    return [["/usr/bin/env", "python3"], [home + "/opt/anaconda3/bin/python3"], [home + "/anaconda3/bin/python3"],
            ["/opt/homebrew/bin/python3"]]
}()

func findPython() -> String? {
    for c in pythonCandidates where c.count == 2 || FileManager.default.isExecutableFile(atPath: c[0]) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: c[0])
        p.arguments = Array(c.dropFirst()) + ["-c", "import numpy"]
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        guard (try? p.run()) != nil else { continue }
        p.waitUntilExit()
        if p.terminationStatus == 0 { return (c.last! as NSString).abbreviatingWithTildeInPath }
    }
    return nil
}

// MARK: - --check: can this Mac run the test? (no load; writes check.json and sensors.json)

func runCheck() -> Never {
    var problems: [String] = []
    print("pastecheck --check(只检查,不加任何负载)")
    print("机器:\(chipName.isEmpty ? "?" : chipName),\(modelID),\(ProcessInfo.processInfo.operatingSystemVersionString)")
    let gpuCores = Int(pc_gpu_cores())
    print("CPU 拓扑:\(topologyText);GPU \(gpuCores > 0 ? "\(gpuCores) 核" : "核数未知")")
    if !topologyOK {
        print("  不是「1 个 Super 簇 + 2 个相同的 M 簇」,完整测试跑不了(清单照样写出来,方便适配)")
        problems.append("CPU 拓扑不受支持")
    } else if !chipName.contains("M5 Max") {
        print("  判定规则只在 M5 Max(Mac Studio)上校准过,这台的结果仅供参考")
    }
    if let g = gamesRunning() { print("游戏在运行:\(g)(测试不会开始)"); problems.append("游戏在运行") }
    print("读 SMC 传感器、识别刷新节拍(约 3 秒)…")
    let rc = sp_probe(runDir)
    let nkeys = Int(sp_probe_nkeys())
    var channels: [[String: Any]] = []
    for i in 0..<Int(sp_probe_nchannels()) {
        var adv = Double.nan
        let name = String(cString: sp_probe_channel(Int32(i), &adv))
        channels.append(["name": name, "stamp_advance_s": adv.isFinite ? adv : NSNull()])
    }
    let pstates = (0..<Int(sp_probe_npstates())).map { String(cString: sp_probe_pstate(Int32($0))) }
    var allBuf = [CChar](repeating: 0, count: 16384)
    _ = pc_power_all_names(&allBuf, Int32(allBuf.count))
    let allChannels = String(cString: allBuf).split(separator: ",").map(String.init)
    switch rc {
    case 0: print("SMC:\(nkeys) 个键,找到了每秒一次的刷新节拍;CPU 能耗计数器在走")
    case -6:
        print("SMC:\(nkeys) 个键,找到了每秒一次的刷新节拍")
        print(powermetricsHint, terminator: "")
        problems.append("CPU 能耗计数器不走(见上面的 powermetrics)")
    case -7:
        print("SMC:\(nkeys) 个键;IOReport 里没有名为 PCPU 的能耗通道(这颗芯片的通道名不一样,见 check.json)")
        problems.append("没有 PCPU 能耗通道")
    case -3:
        print("SMC:\(nkeys) 个键,但没找到每秒刷新的片上温度键(Tp*/Tm*/Tg*/TVD*)")
        problems.append("没找到片上温度的刷新节拍")
    default:
        print("SMC / IOReport 初始化失败(sp_probe = \(rc))")
        problems.append("SMC / IOReport 不可用(\(rc))")
    }
    let fans = FanPin()
    print(fans.control != nil
          ? "风扇:fanctld 在运行,测试期间定在 \(opt.fan == "keep" ? "当前设置" : opt.fan == "auto" ? "自动" : opt.fan + " 转"),结束后恢复"
          : "风扇:没检测到 fanctld,测试期间风扇保持自动(照样能测,阶段之间的转速可能不同)")
    let py = findPython()
    print(py.map { "分析:\($0) 装了 numpy" } ?? "分析:没找到装了 numpy 的 python3(测试照样能跑,装好 numpy 后用 analyze.py 出报告)")
    writeJSON([
        "tool": "pastecheck", "kind": "check", "chip": chipName, "model": modelID,
        "os": ProcessInfo.processInfo.operatingSystemVersionString, "gpu_cores": gpuCores,
        "topology": topologyText, "topology_supported": topologyOK,
        "cpu_map": (0..<ncpu).map { ["cpu": $0, "cluster": Int(cpuCluster[$0]),
                                     "type": String(UnicodeScalar(UInt8(bitPattern: cpuType[$0])))] },
        "probe_rc": Int(rc), "smc_keys": nkeys, "energy_channels": channels, "energy_channels_all": allChannels,
        "perf_state_channels": pstates, "fanctld": fans.control != nil, "python_numpy": py ?? NSNull(),
        "problems": problems,
    ], "check.json")
    let haveSensors = FileManager.default.fileExists(atPath: runDir + "/sensors.json")
    print("清单:\((runDir as NSString).abbreviatingWithTildeInPath)/check.json\(haveSensors ? "、sensors.json" : "(SMC 没读成,没有 sensors.json)")")
    if problems.isEmpty { print("结论:可以开始完整测试(./build/pastecheck,约 15 分钟)"); exit(0) }
    print("结论:现在还不能测 —— " + problems.joined(separator: ";"))
    exit(1)
}
if opt.check { runCheck() }

// MARK: - start

let perPhase = opt.load + opt.cool + opt.base + min(opt.settleMax, 30)  // settling usually takes 15–45 s
let estMin = Double(perPhase * plan.count * opt.reps + 60) / 60
print("pastecheck:\(plan.map(\.name).joined(separator: " → ")) × \(opt.reps) 轮,每次加载 \(opt.load) s,预计约 \(Int(estMin.rounded(.up))) 分钟")
print("输出:\((runDir as NSString).abbreviatingWithTildeInPath)")
if !chipName.contains("M5 Max") {
    print("注意:这台是 \(chipName),判定规则只在 M5 Max(Mac Studio)上校准过,结果仅供参考")
}

if let g = gamesRunning() {
    print("检测到游戏在运行:\(g)。不开始测试。"); exit(3)
}

print("枚举 SMC 传感器、识别刷新节拍(约 3 秒)…")
let initRC = sp_init(runDir)
if initRC == -6 { print(powermetricsHint); exit(1) }
if initRC == -7 { print("IOReport 里没有名为 PCPU 的能耗通道(这颗芯片的通道名不一样),程序没法测 CPU 功耗。"); exit(1) }
guard initRC == 0 else { print("初始化失败(sp_init = \(initRC))"); exit(1) }

// Signals: the first one requests a clean stop; the orchestrator notices within 0.1 s.
signal(SIGPIPE, SIG_IGN)  // a closed stdout pipe must not kill us before the fans are handed back
for s in [SIGINT, SIGTERM, SIGHUP, SIGQUIT] { signal(s, SIG_IGN) }
let signalSources = [SIGINT, SIGTERM, SIGHUP, SIGQUIT].map { s -> DispatchSourceSignal in
    let src = DispatchSource.makeSignalSource(signal: s, queue: .global())
    src.setEventHandler { sp_request_stop() }
    src.resume()
    return src
}
atexit {
    pc_burn_teardown()
    fanPin?.restore()
}

if plan.contains(where: { $0.gpu }) {
    guard let g = GPUBurner() else { print("Metal 初始化失败"); exit(1) }
    g.calibrate()
    g.prepare()
    gpuBurner = g
    print(String(format: "GPU:%@,每次派发 %d 次迭代 ≈ %.1f ms", g.device.name, g.iters, g.dispatchMS))
}

let fans = FanPin()
fanPin = fans
var fanNote = "未改动"
if opt.fan != "keep" {
    if fans.pin(opt.fan) {
        fanNote = "测试期间设为 \(opt.fan),结束后恢复为 \(fans.previous)"
        print("风扇:\(fanNote)。若程序被强制杀掉、崩溃或机器死机重启,风扇会停在 \(opt.fan) 转,运行 `fanctl \(fans.previous == "auto" ? "auto" : "set \(fans.previous)")` 恢复。")
    } else {
        fanNote = "fanctld 不在运行,风扇保持自动"
        print("风扇:\(fanNote)(结果里阶段之间的风扇转速可能不同)")
    }
}

// Over-temperature: the sampler thread stops the loads the moment it reads the frame.
let emergencyCB: @convention(c) () -> Void = { pc_burn_pause(); gpuBurner?.setMode(0) }
sp_set_emergency(emergencyCB)

guard sp_start() == 0 else { print("采样线程启动失败"); exit(1) }

var events: [[String: Any]] = []
var stopReason: String?
var finished = false
let startWall = Date()

func writeMeta() {
    let meta: [String: Any] = [
        "tool": "pastecheck", "version": 2, "started": ISO8601DateFormatter().string(from: startWall),
        "duration_s": Date().timeIntervalSince(startWall),
        "model": modelID, "chip": chipName,
        "os": ProcessInfo.processInfo.operatingSystemVersionString,
        "cpu_map": (0..<ncpu).map { ["cpu": $0, "cluster": clusterName(Int(cpuCluster[$0]))] },
        "options": ["reps": opt.reps, "load": opt.load, "cool": opt.cool, "base": opt.base, "settle_max": opt.settleMax,
                    "fan": opt.fan, "phases": opt.phases],
        "fan": ["note": fanNote, "control": fans.control.map { ($0 as NSString).abbreviatingWithTildeInPath as Any } ?? NSNull(),
                "previous": fans.previous],
        "gpu": ["name": gpuBurner?.device.name ?? "", "cores": Int(pc_gpu_cores()), "iters": gpuBurner?.iters ?? 0,
                "dispatch_ms": gpuBurner?.dispatchMS ?? 0],
        "events": events,
        "planned_events": plan.count * opt.reps,
        "stopped": stopReason ?? NSNull(),
        "finished": finished,  // true only in the last write; a run killed or crashed mid-way never gets it
    ]
    writeJSON(meta, "meta.json")
}
writeMeta()  // rewritten after every phase, so an abnormal exit still leaves a usable event table

// Next SMC tick; nil (with stopReason set) after Ctrl-C/kill, a game starting, or a dead sampler.
func tick() -> Int? {
    let k = sp_wait_tick(3.0)
    if k >= 0 {
        if let g = gamesRunning() { stopReason = stopReason ?? "检测到游戏:\(g)"; return nil }
        return k
    }
    if stopReason == nil {
        let r = String(cString: sp_abort_reason())
        stopReason = sp_stop_requested() != 0 ? "用户中断" : (r.isEmpty ? "采样线程停止(3 秒内没有新的 SMC 节拍)" : "安全中止:\(r)")
    }
    return nil
}

// Arms `fn` for the next tick and returns the tick index at which the sampler actually ran it.
func switchAtNextTick(_ fn: @convention(c) () -> Void, _ phase: String, _ rep: Int, _ seg: String) -> Int? {
    let before = sp_last_act_tick()
    sp_arm(fn, phase, Int32(rep), seg)
    for _ in 0..<3 {
        guard tick() != nil else { return nil }
        let a = sp_last_act_tick()
        if a != before { return a }
    }
    stopReason = stopReason ?? "负载开关没有执行"
    return nil
}

func checkAbort() -> Bool {
    if sp_stop_requested() != 0 { stopReason = stopReason ?? "用户中断"; return true }
    let r = String(cString: sp_abort_reason())
    if !r.isEmpty { stopReason = stopReason ?? "安全中止:\(r)"; return true }
    return false
}

// Waits until the die temperatures stop drifting (mean and max both flat over 8 s) or maxS passes.
func settle(minS: Int, maxS: Int) -> Bool {
    var means: [Double] = [], maxes: [Double] = []
    var lastFrame = -1
    for waited in 1...max(1, maxS) {
        guard tick() != nil, !checkAbort() else { return false }
        let f = sp_last_frame()
        if f != lastFrame {
            lastFrame = f
            let m = sp_last_die_mean(), x = sp_last_die_max()
            if m.isFinite && x.isFinite { means.append(m); maxes.append(x) }
        }
        if waited >= minS && means.count >= 8 {
            let a = means.suffix(8), b = maxes.suffix(8)
            if a.max()! - a.min()! < 0.3 && b.max()! - b.min()! < 0.6 { return true }
        }
    }
    return true
}

// Fans need a few seconds to reach a pinned speed.
if fans.pinned != nil, let target = Double(opt.fan) {
    for _ in 0..<25 {
        guard tick() != nil else { break }
        let f0 = sp_last_fan(0), f1 = sp_last_fan(1)
        if f0.isFinite && abs(f0 - target) < 120 && (!f1.isFinite || abs(f1 - target) < 120) { break }
    }
}

print("等待初始温度稳定…")
sp_set_state("idle", 0, "settle")
let initialOK = settle(minS: 8, maxS: 60)  // false: stopped (signal, game, sampler) before the first load

func runPhase(_ p: PhaseDef, rep: Int) -> Bool {
    if let g = gamesRunning() { stopReason = "检测到游戏:\(g)"; return false }
    sp_set_state(p.name, Int32(rep), "settle")
    if p.gpu {
        guard let g = gpuBurner else { return false }
        g.setMode(1)  // keep-alive from the settle period on, so base and cool frames are live readings
        gpuStarted = true
    }
    guard settle(minS: max(opt.settleMin, p.gpu ? 8 : 0), maxS: opt.settleMax) else { stopAllLoads(); return false }
    if !p.gpu && pc_burn_prepare(Int32(p.threads), p.qos) != 0 {
        stopReason = "创建负载线程失败"; return false
    }
    sp_set_state(p.name, Int32(rep), "base")
    for _ in 0..<opt.base { guard tick() != nil, !checkAbort() else { stopAllLoads(); return false } }

    // The sampler thread starts the load at the next tick (k0) and stops it at tick k0 + load (k1).
    guard let k0 = switchAtNextTick(p.gpu ? gpuStartCB : cpuGoCB, p.name, rep, "load"), !checkAbort() else {
        stopAllLoads(); return false
    }
    print(String(format: "  [%d/%d] %-5@ %@:加载 %d s…", rep, opt.reps, p.name, p.label, opt.load), terminator: "")

    var busySum = [Double](repeating: 0, count: ncpu), busyN = 0, lastSeen = k0
    var peakDie = -Double.infinity, peakTVD = -Double.infinity
    // Frames k0+1 and k1 straddle the switch (busy is sampled ~0.7 s after each tick), so skip them.
    func collect(upTo k1: Int) {
        let f = sp_last_frame()
        guard f > lastSeen, f < k1, f > k0 + 1 else { return }
        lastSeen = f
        for c in 0..<ncpu { let b = sp_last_busy(Int32(c)); if b.isFinite { busySum[c] += b } }
        busyN += 1
        peakDie = max(peakDie, sp_last_die_max()); peakTVD = max(peakTVD, sp_last_tvd_max())
    }
    var cur = k0
    while cur < k0 + opt.load - 1 {
        guard let k = tick() else { stopAllLoads(); return false }
        cur = k
        collect(upTo: k0 + opt.load)
        if checkAbort() { stopAllLoads(); return false }
    }
    guard let k1 = switchAtNextTick(p.gpu ? gpuStopCB : cpuPauseCB, p.name, rep, "cool") else { stopAllLoads(); return false }
    cur = k1
    while cur < k1 + opt.cool {
        guard let k = tick() else { stopAllLoads(); return false }
        cur = k
        collect(upTo: k1)
        if checkAbort() { stopAllLoads(); return false }
    }
    if p.gpu { gpuBurner?.setMode(0); gpuBurner?.waitParked(); gpuStarted = false } else { pc_burn_teardown() }

    // Placement check: expected clusters ≥ 85 % busy, the others ≤ 50 %. -1 in expect = exactly one M cluster.
    var placement: [String: Double] = [:]
    for id in [superID, m0, m1] {
        let cs = cpus(ofCluster: id)
        placement[clusterName(id)] = busyN > 0 ? cs.map { busySum[$0] / Double(busyN) }.reduce(0, +) / Double(cs.count) : .nan
    }
    let busy = { (id: Int) -> Double in placement[clusterName(id)] ?? .nan }
    var ok = busyN > 0
    if p.expect.contains(-1) {
        let one = (busy(m0) >= 0.85 && busy(m1) <= 0.5) || (busy(m1) >= 0.85 && busy(m0) <= 0.5)
        let sup = p.expect.contains(superID) ? busy(superID) >= 0.85 : busy(superID) <= 0.5
        ok = ok && one && sup
    } else {
        for id in [superID, m0, m1] where p.expect.contains(id) ? !(busy(id) >= 0.85) : !(busy(id) <= 0.5) { ok = false }
    }
    let pl = [superID, m0, m1].map { String(format: "%@ %.0f%%", clusterName($0), (placement[clusterName($0)] ?? .nan) * 100) }
    print(String(format: " 峰值 %.1f °C%@;占用 %@", peakDie, ok ? "" : "  ⚠️ 线程没落在预期的簇上", pl.joined(separator: " / ")))
    events.append(["phase": p.name, "rep": rep, "k0": k0, "k1": k1, "threads": p.threads, "gpu": p.gpu,
                   "qos": p.gpu ? "-" : (p.qos == QOS_CLASS_BACKGROUND ? "background" : "user-initiated"),
                   "expect": p.expect.map { $0 == -1 ? "M0|M1" : clusterName($0) }, "placement": placement, "placement_ok": ok,
                   "peak_die": peakDie.isFinite ? peakDie : NSNull(), "peak_tvd": peakTVD.isFinite ? peakTVD : NSNull()])
    return true
}

outer: for rep in 1...opt.reps where initialOK {
    for p in plan {
        let ok = runPhase(p, rep: rep)
        writeMeta()
        if !ok { break outer }
    }
}
stopAllLoads()
fans.restore()
finished = true
writeMeta()
// The sampler thread could in principle sit in a wedged SMC call; loads and fans are already handled,
// so do not let that hang the process.
let watchdog = DispatchWorkItem { print("采样线程 5 秒内没有退出,直接结束(负载和风扇已经处理好)"); exit(5) }
DispatchQueue.global().asyncAfter(deadline: .now() + 5, execute: watchdog)
sp_stop()
watchdog.cancel()
_ = signalSources

if let r = stopReason { print("\n提前结束:\(r)") }
print("数据:\(runDir)/frames.csv(\(events.count) 个阶段)")

if opt.analyze && !events.isEmpty {
    let script = projectDir.appendingPathComponent("analyze.py").path
    if FileManager.default.fileExists(atPath: script) {
        var done = false
        for c in pythonCandidates where c.count == 2 || FileManager.default.isExecutableFile(atPath: c[0]) {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: c[0])
            // After an early stop (a game starting, Ctrl-C) never pull Safari to the front.
            p.arguments = Array(c.dropFirst()) + [script, runDir] + (opt.openReport && stopReason == nil ? [] : ["--no-open"])
            guard (try? p.run()) != nil else { continue }
            p.waitUntilExit()
            if p.terminationStatus != 3 { done = true; break }
        }
        if !done { print("没找到装了 numpy 的 python3;装好后运行:python3 \(script) \(runDir)") }
    }
}
exit(stopReason == nil ? 0 : 4)
