"""生产 gunicorn 配置（省协会 121.43.210.193）。

启动方式见 README「生产部署要点」：nginx :8080 -> 127.0.0.1:8081。
连接预算：3 worker × 每 worker ≤5 连接 ≈ 15，+ 异步任务池，整体控制在 20 以内（方案 §3.3）。
"""

bind = "127.0.0.1:8081"
workers = 3
timeout = 60
graceful_timeout = 30
keepalive = 5
# 定期回收 worker，规避潜在内存增长
max_requests = 1000
max_requests_jitter = 100
accesslog = "-"
errorlog = "-"
loglevel = "info"
