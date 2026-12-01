# 可独立运行的模块

每个下载包都有源码、使用示例和本地测试。以下组件从仓库中的平台源码构建。

- [动态能力雷达](radar-evolution/README.md)按证据给原七轴评分并激活扩展维度。
- [后端构建指纹](backend-fingerprint/README.md)从 Git 提交和选定源码的字节计算构建身份。
- [雷达画框](radar-frame/README.md)生成固定坐标系的投影，区分待激活和未采样。
- [路由健康评分](route-health/README.md)根据延迟、失败、排队和冷却对通道排序。
- [发布预检](release-preflight/README.md)校验发布身份和新进程的连续健康观测。
- [独立审批身份](approval-identity/README.md)归一化身份后判断是否属于自审。

使用 Python 3.11 或更新版本，在仓库根目录执行构建。

```sh
python -B modules/build.py module-dist
```

输出目录中有六个 ZIP 和一份 SHA-256 校验清单。包内的使用说明和测试可单独运行，示例使用合成数据。
