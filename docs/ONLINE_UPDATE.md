# 工位软件更新

由发布维护人员在 Ubuntu 24.04 amd64 构建环境运行以下命令。版本取自上位机源码的 `__version__`。更新量产和研发工位时，请分别登录目标通道。

```sh
python scripts/build_pc_deb.py --output /path/to/new-build
python scripts/prepare_update_release.py /path/to/new-build/rp1-monitor-app_VERSION_amd64.deb \
    --private-key /path/to/operator-key --os-id ubuntu --os-version 24.04 \
    --notes "本次变更说明" --output /path/to/new-manifest.json
```

维护人员保管已有的 Ed25519 私钥，签名工具使用开发依赖中的 cryptography。请将路径和 VERSION 替换为实际构建结果。管理员在量产系统的“软件发布”页面上传签名清单和 DEB，设置最低支持版本。

工位登录后检查该通道，之后每四小时重新检查。点击顶栏版本按钮查看发行说明或下载。客户端下载后核对长度、SHA256 和 Debian 包元数据，将验证过的包保存在用户数据目录。完成安装前检查、复制命令并关闭上位机后，由维护人员在终端执行命令，再打开上位机核对版本。

同机并行使用多个整机工作台时可以继续测试。复制安装命令前，在其他工作台完成保存或上传并关闭窗口，然后在保留的工作台重新检查。
