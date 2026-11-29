"""启动官网与登录授权服务：python website/run_site.py --port 8890"""
import argparse
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

import uvicorn  # noqa: E402

from server.app import create_app  # noqa: E402


def configure_logging():
    """业务日志写入数据目录下的 logs/main.log；只记阶段与结果，不含访问 URL 或凭据。"""
    if os.environ.get('MUMU_SITE_LOG'):
        target = Path(os.environ['MUMU_SITE_LOG'])
    else:
        database = os.environ.get('MUMU_SITE_DB') or os.environ.get('MUMU_HOSTED_DB')
        root = Path(database).parent if database else Path(__file__).resolve().parents[1]
        target = root / 'logs' / 'main.log'
    target.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(target, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s %(message)s'))
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    root_logger.addHandler(handler)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8890)
    parser.add_argument("--no-access-log", action="store_true", help="不记录包含登录参数和个人授权入口的访问 URL")
    args = parser.parse_args()
    log_path = configure_logging()
    print(f"业务日志 {log_path}")
    uvicorn.run(create_app(), host=args.host, port=args.port, log_level="info", access_log=not args.no_access_log)
