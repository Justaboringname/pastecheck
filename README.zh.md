<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/hero-dark.svg">
  <img src="assets/hero-light.svg" width="100%" alt="pastecheck:Apple Silicon 硅脂测试。M5 Max 的硅脂抹匀了吗?分块加热,再比较本该一样的地方。示意图:M5 Max 封装,GPU 芯片挨着 CPU 芯片,CPU 的三个簇排成一行 Super、M0、M1(顺序是从温度推断的)。">
</picture>

<br>

[![License: MIT](https://img.shields.io/badge/license-MIT-788c5d?style=flat-square)](LICENSE)
![Swift · C · Python](https://img.shields.io/badge/code-Swift%20%C2%B7%20C%20%C2%B7%20Python-788c5d?style=flat-square)
![Tested on M5 Max, macOS 27](https://img.shields.io/badge/tested%20on-M5%20Max%20%C2%B7%20macOS%2027-788c5d?style=flat-square)
![Apple Silicon paste test](https://img.shields.io/badge/Apple%20Silicon-paste%20test-d97757?style=flat-square)

[English](README.md) · **简体中文**

</div>

_最后更新:2026-12-08_

**pastecheck** 不拆机,测 Apple M5 Max(或 M5 Pro)的硅脂抹得匀不匀。它按四种方式给芯片加负载——只加载 Super 簇、Super 簇加一个 M 簇、全部 CPU、GPU——按 SMC 每秒一次的刷新节拍记录全部片上温度探头;从停负载后头几秒降了多少温,算出每个探头的「每瓦温升」,再比较本该一样的地方:两个完全相同的 M 簇、GPU 的几个分区、6 个 Super 核的同位置探头。结论三选一:**均匀 / 可疑 / 无法判断**。报告是自包含的 HTML,深浅色自动切换。

## 参考机的结果

仓库里带了一次完整测试的数据:Mac Studio M5 Max(`Mac17,14`,32 核 GPU,macOS 27.2.1),14 分钟、12 次加载,结论 **均匀**。原始数据和报告在 [`data/mac-studio-m5max-2026-12-08`](data/mac-studio-m5max-2026-12-08)。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/checks-dark.svg">
  <img src="assets/checks-light.svg" width="100%" alt="参考机五项差别的大小和各自的阈值:M1 对 M0 10%(阈值 15%);GPU 分区 A 和 B 0%(阈值 15%);GPU 分区 C 和 D 3%(阈值 15%);C·D 这对对 A·B 19%(阈值 30%);Super 核同位置探头最大偏离 22%(阈值 25%)。五项都在阈值以内。">
</picture>

| 比较 | 结果 | 阈值 |
|---|---|---|
| M1 对 M0(两个相同的 M 簇) | +10%(±2%);只看全核负载:+10%(±1%) | ±15%,两种估计都超才算 |
| GPU 分区 A·B(CPU 负载加热得多的一对) | B 比 A +0%(±4%) | ±15% |
| GPU 分区 C·D(CPU 负载加热得少的一对) | D 比 C −3%(±0.5%),逐个探头对比 | ±15% |
| GPU 两对之间:C·D 对 A·B | +19%(±1%) | ±30% |
| Super 核同位置探头 | 最大偏离 +22% | +25% |

± 是「留一轮」折刀法估计的标准误;差别还得超过 3 倍标准误才算数。轮间波动 2.6%。12 次冷却里有 4 次碰上后台程序短暂占用了某个核,受影响的探头读数(1.2%)逐个剔掉了。

## 只看温度,推断各个簇在芯片上的位置

芯片上一块发热,旁边的块也跟着热,离得越近热得越多。下表是这种「被邻居加热」里快的那部分,按每瓦算(每组探头的截尾均值,°C/W):

| 探头 ↓ · 热源 → | Super | M0 | M1 |
|---|---|---|---|
| Super 核(18 个探头) | **1.05** | 0.18 | 0.05 |
| M0 簇(19) | 0.08 | **1.12** | 0.19 |
| M1 簇(19) | 0.02 | 0.21 | **1.23** |

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/layout-dark.svg">
  <img src="assets/layout-light.svg" width="100%" alt="从温度推断的布局示意图(镜像排法同样成立):三个 CPU 簇排成一行 Super、M0、M1。每瓦:Super 加热 M0 0.08、M0 加热 Super 0.18 °C;M0 加热 M1 0.21、M1 加热 M0 0.19;Super 和 M1 几乎不互相加热(0.02、0.05)。Super 的第 1、5 个核挨着 M0。探头 Tp1* 在 Super/M0 交界,Ts0K 在 M0/M1 交界。GPU 芯片在这一排的一条长边外,距离测不出来。M1 每瓦比 M0 热 10%,远离 M0 的一侧多一些。">
</picture>

正着看、反着看结论一样:Super 簇能把 M0 加热,却几乎碰不到 M1;M0 和 M1 互相加热。所以三个簇排成一行,**Super – M0 – M1**,M0 在中间。温度分不出左右,镜像过来的排法同样成立。数据还能说明这些:

- 6 个 Super 核里,被 M0 加热最多的是第 1 和第 5 个(按传感器键名顺序;0.25–0.37 °C/W,其余四个 0.12–0.20),所以它们挨着 M0。
- Super 簇的 5 个簇级探头 `Tp1*` 被 M0 和被 Super 加热得差不多(每瓦 0.19–0.30 和 0.18–0.30 °C),所以位置在 Super 和 M0 交界处。`Ts0K` 被 M0 和 M1 加热得差不多(0.56、0.53),所以在 M0 和 M1 交界处。`Ts0G`、`Ts0C` 挨着 Super 簇,`Ts00`、`Ts04` 挨着 M1。
- M1 和 M0 是镜像摆放的:键名序号相同的探头面对面(M1 加热 M0 各探头的程度,和 M0 加热 M1 对应探头的程度,相关系数 0.77)。
- GPU 加载时 M0 和 M1 热得一样多(每瓦 GPU 功耗 0.025 和 0.024 °C),两个簇里被 GPU 加热最多的也是同一批位置的探头(相关系数 0.50)。两个簇又是镜像的,所以 GPU 芯片在这一排的一条长边外,而不是在一端。Super 簇和 GPU 之间的关系读不准:GPU 阶段 Super 簇的功耗通道会多出约 2 W,但这些不是核心在干活。
- M1 在这一行的末端,每瓦温升最高,比 M0 高 10%。它的 19 个探头个个都比 M0 里对应的探头热,远离 M0 的一侧更多:朝着 M0 的那一半探头中位数 +6%,另一半 +15%。末端的块旁边能分摊热量的硅片少,这和数据对得上;但那一侧的硅脂或散热器接触差一点,看起来也会一样。其他 M5 Max 用户的数据能把这两种情况分开。(另一端的 Super 簇没法这样比:它的 30 W 摊在更大的一块上。)
- GPU 分区的位置只能粗略推断:只加载 CPU 时 GPU 断电,每个分区只报一个共用读数;分区 A、B 的这个读数和 `Ts0a`、`Ts0U` 两个探头相差不超过 1/64 °C,所以分区「被 CPU 加热多少」只说明这一个探头在哪。B 的(`Ts0U`)被三个 CPU 簇都加热,A 的(`Ts0a`)被 M0 和 M1 加热,C 的主要被 M0、D 的主要被 M1 加热。

**和芯片照片对照。** [Counterpoint 的拆解文章](https://counterpointresearch.com/cn/insights/apple-m5-pro-chip-teardown-analysis)里有一张免费的 CPU 芯片标注图;M5 Pro 和 M5 Max 用的是同一颗 CPU 芯片(Counterpoint;[TechInsights](https://techinsights.com/blog/what-die-level-analysis-reveals-about-apples-m5-pro-gpu-design))。图上 6 个 Super 核在一端,排成一排 4 个加一排 2 个;旁边是一个 6 核的 P 核簇,再往外的另一端是第二个,每簇两排、每排 3 个;通往 GPU 芯片的连接(「Fusion Architecture」)沿着一条长边。温度数据有四处和它对得上,而且这四处都是另一个从没看过照片的分析先推出来的:

1. 顺序是 Super – M0 – M1。macOS 的 M0 是中间那个簇(Counterpoint 编号的 CPU1–6 P 核),M1 是最外端那个(CPU7–12);
2. GPU 芯片在这一排的一条长边外,而不是在一端;
3. 6 个 Super 核里有 2 个被 M0 加热得比其余 4 个多得多:照片上 M0 就紧挨着那排 4 个 Super 核的一端;
4. 每个 M 簇里都有一半探头被 GPU 加热得更多,正好对应「一排 3 个核挨着连接那条边」。

照片也解释得通 Super 核之间的差别(最大偏离 +22%):那排 4 个里,中间的核两边都是热邻居;挨着 M0 的端头那个,旁边是闲着的簇;那排 2 个离得远一些。照片上的哪个核对应哪三个传感器并不知道,所以这只是对得上,不是证明。照片版权归原作者,这里不转载。

## 用法

```bash
make
./build/pastecheck --check
./build/pastecheck
```

pastecheck 本身不需要 `sudo`,但测试期间要有一个 root 权限的 `powermetrics` 在跑(见[需要什么](#需要什么)),`--check` 会告诉你。`--check` 约 5 秒,不加任何负载:检查这台 Mac 能不能测(CPU 拓扑、传感器、能耗计数器、风扇控制、numpy),并把传感器和能耗通道清单写进 `runs/<时间>-check/`。完整测试把 S6 → S6M → ALL → GPU 跑 3 遍,每次加载 15 秒、冷却 15 秒,约 14 分钟,跑完用 Safari 打开报告。

| 选项 | 含义 |
|---|---|
| `--reps N` | 跑几遍(3) |
| `--load S`、`--cool S`、`--base S` | 加载、冷却、基线秒数(15、15、6);冷却不到 12 秒时报告只给「无法判断」 |
| `--settle-max S` | 阶段之间等温度稳定的最长秒数(45) |
| `--fan RPM\|auto\|keep` | 测试期间的风扇转速,通过 fanctl 设置(2000,允许 1000–6000,结束后恢复) |
| `--phases S6,S6M,ALL,GPU` | 跑哪些阶段;另有 `Mbg`(一个 M 簇在 background 优先级下低频运行) |
| `--smoke` | 冒烟测试:跑 1 遍、每段 6 秒,约 2–3 分钟,只用来确认程序能跑 |
| `--out DIR`、`--no-analyze`、`--no-open` | 输出目录;跑完不出报告;出报告但不打开 Safari |

阶段:**S6** 开和 Super 核数一样多的线程,调度器把它们放在 Super 簇上。**S6M** 再加一个 M 簇的线程,它们会落在某一个 M 簇上,每轮不一定是哪个,所以三轮下来两个 M 簇通常都能被单独加载到。**ALL** 加载全部核心。**GPU** 在全部 GPU 核上跑 Metal FMA 内核。

已有数据重新出报告:`python3 analyze.py data/mac-studio-m5max-2026-12-08`(或任何 `runs/<时间>`)。`summary.json` 里的 `groups` 是 Super、M0、M1、GPU 各组探头每瓦温升的中位数。`make test` 用一份已知答案的合成数据检查分析能不能还原出设定值,不碰硬件。

## 需要什么

- **Apple M5 Max 或 M5 Pro**:1 个 Super 簇 + 2 个相同的 M 簇。只在上面那台 Mac Studio 上测过。M5 Pro 用的是同一颗 CPU 芯片([Counterpoint](https://counterpointresearch.com/cn/insights/apple-m5-pro-chip-teardown-analysis)),应该能跑,没测过;如果它的 GPU 分不出 4 个分区,GPU 的三项比较都会跳过,结论只看 CPU 的比较。CPU 布局不一样的芯片会被拒绝:比较依赖这种布局,而且它们的传感器和能耗通道都不一样;`--check` 照样会写出清单,开个 issue 附上 `check.json` 和 `sensors.json`,就能帮忙适配。
- **Xcode Command Line Tools**(`xcode-select --install`),提供 clang 和 swiftc。
- **装了 numpy 的 python3**,用来出报告。
- **测试期间要有一个 root 权限的 `powermetrics` 在跑。** 在测试机上,pastecheck 读的 IOReport CPU 能耗计数器只有在它采样 CPU 功耗时才会更新;`--check` 会告诉你。在另一个终端窗口开着:

  ```bash
  sudo powermetrics --samplers cpu_power -i 1000 -o /dev/null
  ```

  [fanctl](https://github.com/Justaboringname/fanctl) 的守护进程跑的就是这条命令。
- **可选:fanctl**,测试期间把风扇定在 2000 转,让每个阶段的散热条件一样。没有它风扇保持自动,照样能测。
- **机器空闲。** 有别的重负载时轮与轮对不上,结论会变成「无法判断」。

## 安全

- 任一 CPU 核心或 GPU 探头超过 98 °C,或固件热点估计(`TVD*`)超过 97 °C,采样线程在同一秒停掉全部负载,测试结束。
- 正常结束、Ctrl-C、SIGTERM/SIGHUP/SIGQUIT、超温中止都会把风扇恢复成原来的设置,每条路径都在参考机上试过。`kill -9`、程序崩溃、死机或重启时来不及恢复,fanctl 会继续维持设定转速,这时运行 `fanctl auto`;它自带的 100 °C 保护照常有效。
- 有几个游戏进程(英雄联盟、MoSim)在运行时,测试不开始、正在测就停下(名单在 `src/pc.c` 的 `pc_games_running` 里)。
- 采样全在进程内(SMC、IOReport、`host_processor_info`),测试过程中不启动任何别的程序。
- 测超温路径:`PASTECHECK_DIE_LIMIT=50 ./build/pastecheck --phases S6 --reps 1` 会在第一次加载开始后一两秒内触发中止(之前照常要等风扇和温度稳定)。

## 原理

1. **对齐刷新节拍。** 片上温度每秒整齐刷新一次,分辨率 1/64 °C。采样线程锁定这个节拍,就在节拍上开关负载(参考机上落在节拍后 0–1 ms),每次开关都记进 `frames.csv`。
2. **快速降温。** 读数对功率阶跃呈约 1.3 秒的一阶响应;1 Hz 下分不出这是物理过程还是固件平滑。停负载那一刻的温度,减去冷却第 7–15 秒拟合直线外推回停负载时刻的值,就是「芯片 → 顶盖 → 硅脂 → 散热器」这段的温差;散热器整体的慢降温和上一轮的残留都被扣掉。每个探头单独做抗干扰拟合(重复中位数,剔除偏高的点),后台程序偶尔短暂叫醒某个核时,只扔受影响的那个探头的那一次。
3. **每瓦温升。** 对每个探头,用所有加载的快速降温,对 Super、M0、M1、GPU 各自的功耗变化(来自 IOReport 能耗计数器)做线性回归,得到各块的 °C/W。误差用「留一轮」折刀法估计。
4. **比较本该一样的地方。** M0 对 M1 用两种方法估计:所有负载一起回归;只看全核负载(两簇同时、同功率)。两种都超过阈值、方向一致才算异常。GPU 分区按被 CPU 负载加热的多少配成两对;同一对里探头按键名一一对应时逐个探头对比,否则比截尾均值;两对之间也比。Super 核按同位置探头比较。阈值在冒烟测试之后、完整测试之前定下,之后的每一处改动和理由都写在 `analyze.py` 开头。

## 局限

- **只能发现局部的不均匀**:某块没盖到、有气泡、一边特别薄。整层太厚、太薄、干了,各处都一样,测不出来。要看整体,和自己以前的测试比(报告会自动对比上一次);同型号的机器也会和这里的参考机并排列出来,只列数字、不下结论,因为一台机器代表不了同型号的平均水平。
- **顶盖会摊平差异。** Mac Studio 里的 M5 Max,CPU、GPU 两颗芯片封在同一块金属顶盖下([ChargerLAB 拆机](https://www.chargerlab.com/teardown-of-the-apple-mac-studio-m5-max-a3545/)),能碰到的硅脂在顶盖和散热器之间;顶盖横向导热,局部缺陷反映到片上探头时已经被摊平,只有比较明显的才看得出来。
- **两边的余量不对称。** 参考机上几项比较本来就偏离 0,多半因为布局:M1 对 M0 +10%(阈值 15%)、GPU 的 C·D 对 A·B +19%(阈值 30%)、Super 第 2 个核的第 1 个探头 +22%(阈值 25%,标准误只有 0.5%)。所以缺陷落在本来就偏热的一侧更容易触发——整个 M1 再热约 5%、或 C 和 D 都再热约 9% 就超了;落在另一侧要整个 M0 热约 30%、或 A 和 B 都热约 70% 才超。GPU 同一对里的比较是平衡的(0% 和 3%);Super 那项,第 2 个核的第 1 个探头再热约 2% 就超,最凉的那个核整个要热约 40%。同型号的机器多了以后,和它们比会比和 0 比更公平。
- **阈值来自一台机器。** 是经验值,用参考机和合成数据检查过,不是厂家标准。
- **「可疑」也可能来自芯片布局。** 靠边的块本来就每瓦更热,单靠一台机器分不开。
- **只有 1 Hz。** 秒级以下的变化看不到。外推法假设冷却第 7 秒后快速成分已经衰减完;按测得的冷却时间常数(Super 1.24 秒、M 1.35 秒、GPU 1.57 秒),每瓦温升因此偏小约 0.4%、0.7%、1.6%;同一类探头之间的比较几乎不受影响(不到 1 个百分点,GPU 各分区的时间常数略有不同)。

## 这台机器上摸清的传感器事实(Mac17,14,macOS 27.2.1)

| 键 | 含义 |
|---|---|
| `Tp00`…`Tp0y`(18 个) | 6 个 Super 核 × 每核 3 个探头,按键名顺序三个一组,第 3 个最热 |
| `Tp1E/1I/1Q/1U/1g` | Super 簇的簇级探头,在 Super 和 M0 交界处(按它们被加热的情况推断) |
| `Tm00`…`Tm1I`(19 个) | M0 簇;`Tm1M`…`Tm2n`(19 个)是 M1 簇,两簇按键名顺序一一对应(参考机上相关系数 0.91) |
| `Tm0y`、`Tm2T` | 和 `Tp0a` 读数完全相同(副本) |
| `Tg*`(84 个) | GPU;GPU 断电时只报 4 个值,每个分区一个(20/24/20/20 个探头),这时分区 A 的值等于 `Ts0a`、B 的等于 `Ts0U`(相差不超过 1/64 °C) |
| `TVD*` | 固件估算的热点,各比所管那组里最热的探头高约 8–11 °C(`TVDC` = `TVDP`:Super;`TVDM`:M 簇;`TVDG`:GPU;`TVDA`:`Ts*`)。`TVD0` 是其中最大的,`TCMb` = 上一帧的 `TVD0` |
| `Ts0d`、`Ts0g` | GPU 探头的副本 |

- 刷新:芯片上的键(`Tp/Tm/Tg/Ts/TVD`,以及不随负载变化的 `TH*`)在同一时刻更新;`PSTR`、PMIC 的键(`TPD*/TRD*/TUD*`)、`Tf*` 晚 0.5 秒;风扇约每秒 4 次。
- 线程落点:6 个非 background 线程 → 只占 Super 簇;12 个 → Super + 某一个 M 簇(每次不一定是哪个);18 个 → 全部;background 优先级 → 某一个 M 簇,低频(约 1.6 W)。1 个线程会在 6 个 Super 核之间来回跳。
- 第一版用 6 个 user-interactive 烧机线程跑满 Super 簇时,默认优先级的主线程被饿住 0.1–0.35 秒,所以负载改由高优先级的采样线程来开关(烧机线程现在低一档)。

## 许可

MIT,见 [LICENSE](LICENSE)。
