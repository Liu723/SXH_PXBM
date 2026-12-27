"""生产 gunicorn 配置（省协会 121.43.210.193）。

启动方式见 README「生产部署要点」：nginx :8080 -> 127.0.0.1:8081。

连接预算（方案 §3.3，RDS 为共享实例，硬上限 20 条）：
    3 worker × 2 线程 = 6 条（每线程最多 1 条，CONN_MAX_AGE=60 复用）
    + 异步任务池 2 条 + 运维/隧道预留 2 条 = 10 条，余 10 条给发布与排查。
改动 workers/threads 后请同步 settings，`manage.py check` 会用 platform.E001 校验是否超限。
"""

import os

bind = "127.0.0.1:8081"

# gthread：允许每 worker 内并发处理，同时把数据库连接数钉在 workers × threads
worker_class = "gthread"
workers = int(os.environ.get("GUNICORN_WORKERS", "3"))
threads = int(os.environ.get("GUNICORN_THREADS", "2"))

timeout = 60
graceful_timeout = 30
keepalive = 5
# 定期回收 worker，规避潜在内存增长
max_requests = 1000
max_requests_jitter = 100
accesslog = "-"
errorlog = "-"
loglevel = "info"
