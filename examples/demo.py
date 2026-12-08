#!/usr/bin/env python3
"""端到端调用样例：导入 -> 查算 -> 合法勘误（含变更段回执）-> 矛盾勘误退回 -> 再查算。

仅使用标准库，可在容器内或宿主机直接运行：

    python examples/demo.py                       # 默认 http://127.0.0.1:8000
    BASE_URL=http://localhost:8000 python examples/demo.py

每一步都会打印请求与响应，便于对照“勘误”和“查算”的完整链路。
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:8000")
HERE = os.path.dirname(os.path.abspath(__file__))


def call(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        BASE_URL + path, data=data, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def show(title: str, method: str, path: str, status: int, body: dict) -> None:
    print(f"\n=== {title} ===")
    print(f"--> {method} {path}")
    print(f"<-- {status}")
    print(json.dumps(body, ensure_ascii=False, indent=2))


def load(name: str) -> dict:
    with open(os.path.join(HERE, name), encoding="utf-8") as fh:
        return json.load(fh)


def main() -> None:
    # 0. 健康检查
    status, body = call("GET", "/health")
    show("健康检查", "GET", "/health", status, body)

    # 1. 导入固定水位集合（若已导入会返回 409，样例继续即可）
    status, body = call("POST", "/points/import", load("sample_import.json"))
    show("导入测点（发布版本 1）", "POST", "/points/import", status, body)

    # 2. 查算：测点内水位
    status, body = call("GET", "/capacity?level=180")
    show("查算水位 180cm（恰为测点）", "GET", "/capacity?level=180", status, body)

    # 3. 查算：相邻点线性插值
    status, body = call("GET", "/capacity?level=170")
    show("查算水位 170cm（160 与 180 之间线性插值）", "GET", "/capacity?level=170",
         status, body)

    # 4. 查算：超范围不外推
    status, body = call("GET", "/capacity?level=999")
    show("查算水位 999cm（超范围，拒绝外推）", "GET", "/capacity?level=999",
         status, body)

    # 5. 合法勘误：更正 140 的库容/权重，并把 160 升为核定点
    status, body = call("POST", "/points/corrections",
                        load("sample_correction.json"))
    show("合法勘误（回执列出拟合值改变的相邻水位段）", "POST",
         "/points/corrections", status, body)

    # 6. 再查算，确认版号已切换
    status, body = call("GET", "/capacity?level=170")
    show("勘误后再查 170cm（返回新版号）", "GET", "/capacity?level=170",
         status, body)

    # 7. 矛盾勘误：把最高水位核定为 900，低于上游核定点 2600，整批退回
    status, body = call("POST", "/points/corrections",
                        load("sample_conflict.json"))
    show("矛盾勘误（核定点随水位下降，409 整批退回，原曲线照用）", "POST",
         "/points/corrections", status, body)

    # 8. 退回后查算，版号保持不变
    status, body = call("GET", "/capacity?level=170")
    show("退回后再查 170cm（版号不变）", "GET", "/capacity?level=170",
         status, body)

    # 9. 当前曲线与历史版本
    status, body = call("GET", "/curves/active")
    show("当前已发布曲线", "GET", "/curves/active", status,
         {"version": body.get("version"),
          "point_count": body.get("point_count"),
          "points": body.get("points")})


if __name__ == "__main__":
    main()
