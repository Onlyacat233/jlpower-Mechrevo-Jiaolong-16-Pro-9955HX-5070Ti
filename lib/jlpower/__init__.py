"""jlpower —— MECHREVO 蛟龙16 Pro 的场景化功耗控制。

分层：
  backends  底层动作（EC / MUX / CPU / GPU）
  engine    把 profile 翻译成一组动作并执行（唯一写者）
  daemon    系统 D-Bus 服务 + 插拔电自动切换
  CLI / 托盘 / KWin 脚本  都是 daemon 的客户端
"""

__version__ = "1.0.0"
