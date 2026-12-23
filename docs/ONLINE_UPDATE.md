# 工位软件更新

由发布维护人员在 Ubuntu 24.04 amd64 构建环境运行以下命令。版本取自上位机源码的 `__version__`。更新量产和研发工位时，请分别登录目标通道。

```sh
python scripts/build_pc_deb.py --output /path/to/new-build
python scripts/prepare_update_release.py /path/to/new-build/rp1-monitor-app_VERSION_amd64.deb \
    --private-key /path/to/operator-key --os-id ubuntu --os-version 24.04 \
    --notes "本次变更说明" --output /path/to/new-manifest.json
```

维护人员保管已有的 Ed25519 私钥，签名工具使用开发依赖中的 cryptography。请将路径和 VERSION 替换为实际构建结果。管理员在量产系统的“软件发布”页面上传签名清单和 DEB，设置最低支持版本。

工位登录后检查该通道，之后每四小时重新检查。点击「软件更新」查看发行说明或下载。客户端下载后核对长度、SHA256 和 Debian 包元数据，将验证过的包保存在用户数据目录。

1. 完成测试、保存和上传，断开后台连接，关闭其他工作台。用最后一个窗口执行「安装前检查」。
2. 点击「复制升级并重开命令」，粘贴到当前桌面用户的终端。正常关闭最后一个工作台后按回车。只有 apt 安装步骤使用 sudo。
3. 安装命令会再次核对包文件、工作台和本机工位状态。安装成功后，系统包和 Python 实际加载的版本必须均与下载目标一致。工作台将以原用户打开，保留普通或工厂模式。可在窗口标题核对版本。

从旧版首次升级可使用随包提供的升级脚本。直接双击 DEB 或单独执行 apt 时需自行打开程序。新版启动时只会请求同一用户、同一工位目录和端口且确认空闲的旧后台正常退出。若仍有连接或待写入数据，先完成保存并断开连接，再关闭全部工作台后重新打开。安装脚本不会以管理员身份启动图形界面。
