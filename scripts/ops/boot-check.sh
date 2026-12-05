#!/bin/bash
# 全服务自愈入口：容器重启/休眠恢复后所有进程归零，委托 start-all.sh（幂等）拉起
# 触发方式：SSH 登录（/etc/profile.d 钩子）或手动执行
exec /opt/start-all.sh
