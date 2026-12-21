# 标零前的驱动构建与检查

## Motors 2.3.4 与旧版 LRO

从上位机 `0.4.6+20261221.4` 起，SYS-005 标零预检、SYS-006 只读复查和原生标定检查支持 [Deploy f689e1c3](https://github.com/Roboparty/roboparty_deploy/commit/f689e1c3379d7e009510e31959b70b99aab9c4cf) 选择的 [Motors 2.3.4](https://github.com/Roboparty/roboparty_motors/tree/015ebe2340d9dfea4e1ddfa2c278378514ae584b/src/drivers/lro)，并保留[旧版基准](https://github.com/Roboparty/roboparty_motors/tree/a5c930a06a1648c2bc15c2c83ad0512ee9185258/src/drivers/lro)。标零终端显示匹配的 LRO 源码基准。该信息不能证明整个软件包的版本、电机固件版本或实机标定结果。

上位机按整组 SHA-256 核对 `lro_motor_driver.cpp` 和 `lro_motor_driver.hpp`。新组摘要前缀分别为 `7665990ea5bc` 和 `6464feb48f82`，旧组为 `0d593b397b10` 和 `ba9c9192ba95`。如提示混用或修改，请核对两个文件是否来自同一份已审查的 Motors 源码，并核对对应构建产物。现场确认前后须保持同一组。机器人端两个预检工具的内容和校验值沿用上一版，已有匹配工具无需为本次升级重装。

2.3.4 增加普通 CAN 支持，LRO 构建增加 `motors_can` 依赖。已核对 CAN-FD 的位置偏移、反馈解析、标零指令和八槽批量 MIT 编码，原有 SocketCAN FD 与 Python 绑定源文件未变。本次仅适配 24/28 轴四路 CAN-FD LRO 标定，未开放普通 CAN、其他轨迹或限位动作。新旧驱动的源码、产物与构建记录仍需一致。离线文件核对不能代替现场验证。

## 标定检查中的只读核验

在“标定检查”点击“连接并核对”时，上位机优先验证已有的 `runtime-build.json`。记录确实不存在且当前 Deploy 是 colcon 独立安装时，直接核查最近一次构建的结束事件、依赖包状态、CMake 路径、安装清单、源码和二进制指纹。使能前会再次核对。仅在当前会话内复用核对结果，不安装、不编译、不写入记录。已有记录无效、布局混用、构建失败或文件改变时继续阻止操作。核验阶段退出只说明本次没有发送使能指令，不能证明电机已失能。

## 独立标零流程

标零前，上位机核对当前 deploy 源码、已安装驱动和构建记录。机器人采集端安装包随附 `scripts/calibration_runtime.py` 和 `scripts/update_deploy.sh`。现有采集端如缺少这两个文件，使用上位机「设备设置 → 机器人采集端管理」更新一次安装包。

在上位机的「角度与标定」打开标零流程并核对机器人身份、SSH 绑定和机型。确认现场条件后，上位机使用机器人已安装的构建工具，优先复用与当前源码和安装产物匹配的记录。需要构建时，以普通机器人账号编译并写入记录。若运控、标零或其他电机工具仍在运行，退出这些工具后再开始。

## SYS-005、SYS-006 与 Windows 压缩包

`calibration_preflight.py` 在机器人上读取部署目录的文件。旧版直接比较文件字节，Windows 的 CRLF 比 Linux 的 LF 多一个回车字节，内容相同也可能被拒绝。

- 对 `scripts/set_zero.py`、24/28 轴标零 YAML、RP1.3.4 配套 `robot.yaml` 和 LRO 的 `.cpp`、`.hpp`，先查原始 SHA-256。若未命中，只在内存中将 CRLF 换成 LF，再和原有审查值比较。允许混合换行，保留缩进、尾空格、空行、文件末尾换行和编码差异。不会改写任何部署文件。
- 使用命中的审查值识别旧版或 RP1.3.4。原来的偏移配对、路径、进程、CAN、机型和二次确认检查继续执行。仍提示“重新审查”时按终端中的文件路径核对部署版本和内容，不能把现场文件的新哈希直接加入白名单。
- `calibration_runtime.py` 对有 `.git` 的工作区继续按 Git 索引及子模块清点。仅在根目录没有 `.git` 时扫描解压目录，排除根目录的 `build/`、`install/`、`log/`，不套用 Git 忽略规则。请使用可信且完整的源码包，包含 motors、imu、inference 及所需子模块源码和本地依赖。嵌套 Git 元数据、源码符号链接、空的必需子模块或损坏的 Git 工作区会阻止核验。目录清点不证明 Git 提交号，也不会改变“同步部署版本”的校验规则。
- 构建记录、安装产物、采集端工具和 ZIP 内文件仍按原始字节核对。已有构建后再改换行，可能要求重新核对或补编译。电机控制、限位动作等接口继续要求原始字节与审查版本一致。
- 使用包含本修复的上位机后，须在允许维护的窗口通过「设备设置 → 机器人采集端管理」更新配套工具。即使采集程序版本号相同，仍需核对工具包。上位机的 `calibration.py` 会核对两个远端工具的原始 SHA-256，不匹配时拒绝执行。

SYS-006 标零位复查使用上位机随 SSH 发送的只读工具。`joint_angle_monitor._read_binding` 在首次读取和每轮采样前，分别通过 `postzero_reader.load_configuration` 和 `calibration_mapping.encoder_observation_mapping` 核对标零 YAML、机器人配置以及关节换算相关的 C++ 源码和头文件。只读角度监控与 SYS-006 共用这条路径。先按原字节匹配，仅在未命中时尝试将 CRLF 转为 LF。界面和记录沿用命中的已审查版本，偏移、机型或映射不匹配仍会阻止继续采样。策略增益版本的只读换算仍然不授权电机控制。

离线回归可运行 `python -m pytest -q tests/test_calibration_revision_preflight.py tests/test_calibration_diagnostics.py tests/test_sys006_line_endings.py tests/test_zero_reference_end_to_end.py`。这些测试使用合成脚本和配置，仅验证预检与构建记录判定，不启动标定或连接设备。

## 在机器人终端拉取并编译

退出运控、标零和其他电机工具后，用机器人普通账号执行。以下命令用于 `/home/robo/roboparty_deploy` 尚未建立的情况。

```bash
cd /home/robo
git clone --branch main --recurse-submodules https://github.com/Roboparty/roboparty_deploy.git
cd roboparty_deploy
source /opt/ros/jazzy/setup.bash
colcon build --packages-up-to roboparty_inference
```

也可以执行完整的 `colcon build`。已有 Git 工作区时，先在该目录执行 `git pull --ff-only` 和 `git submodule update --init --recursive`，再编译。

构建成功后回上位机打开整机标定。上位机优先复用有效的构建记录。首次使用终端构建时，它会核对最近一次 colcon 的成功回执、当前源码及实际安装产物，然后写入可复用记录。记录缺失且现有构建无法核验时，按需补编译。GitHub 拉取和终端构建直接使用上述命令。

工具依赖本机 ROS Jazzy 和随 deploy 提供的第三方归档。上位机补编译采用单任务、非 CPU0 运行。`code_built` 表示当前源码、Python ABI 和安装产物已核对，实机标定仍在现场独立进行。

## 会修改机器人哪些地方

| 位置 | 作用 |
| --- | --- |
| `~/.local/share/rp1-collector-managed/releases/<release>/scripts/` | 随采集端安装包交付的构建和部署更新工具 |
| `/home/robo/roboparty_deploy/build/` | 编译中间文件 |
| `/home/robo/roboparty_deploy/install/` | 更新电机驱动、IMU 和推理的安装产物，以及构建系统安装的脚本/资源 |
| `/home/robo/roboparty_deploy/log/` | colcon 构建日志 |
| `/home/robo/.local/state/rp1-monitor/calibration/runtime-build.json` | 当前构建记录 |
| 同目录 `runtime-build-*.json` | 每次成功构建的历史记录，使用唯一文件名保留 |

构建和 GitHub 更新步骤只准备部署源码、编译产物和构建记录。电机、推理、CAN 总线和现场标零操作保持独立。

## 上位机流程变化

重启上位机后，在“角度与标定”打开标零流程：

1. 核对在线采集连接、机器人身份、SSH 绑定和弹窗中的“标零机型”。有明确绑定配置时自动选24/28；没有时必须独立人工选择。此流程不要求先有角度、关节名称或参考姿态；角度表的显示数量不参与选型，旧角度也不用于标零或保存参考。
2. 完成现场确认，再打开独立终端。终端检查脚本、配置和已审查的 LRO 驱动源码，并使用已安装的工具检查或生成构建记录。
3. 终端内仍需 SSH/sudo 认证及明确的 `CALIBRATE 24` 或 `CALIBRATE 28` 确认，随后才运行原有标零脚本。上位机不会因终端打开或脚本退出就判定标零成功。

109 固件的被动监听解析已在本机回放中按低三位故障码、8/12 字节 Type1 帧修正。该代码没有自动同步到机器人；旧版健康快照补丁不能直接套到新 deploy。

自动限位运动仍未开放。当前已完成模拟执行和离线比较；真机还需要逐电机位置/原始负载的真实接收证据、停止确认及具体运动参数。构建记录只解决“实际安装的是否为这次编译代码”，不能代替这些条件。

具体机器人的构建产物哈希和现场操作记录应单独保留，不随电脑端源码发布，也不作为其他机器人已完成构建或标定的证明。
