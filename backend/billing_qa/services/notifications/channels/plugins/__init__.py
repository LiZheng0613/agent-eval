"""独立内部定制通知通道插件放置目录（``pkgutil.iter_modules`` 自动发现）。

在此目录新增 ``*.py``（文件名不以 ``_`` 开头）并在其中使用
``@register_notification_channel`` 注册通道即可；也可通过环境变量
``NOTIFICATION_PLUGIN_MODULES`` 挂载外部扩展包而无需改动镜像源码。
"""
