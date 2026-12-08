# 水库库容曲线查算 API（单座水库）

按库容曲线把日水位（整数厘米）换算成库容（立方米）。支持导入固定水位
测点集、加权保序拟合（核定锚点强制取实测值）、批量勘误并回执受影响水位
段、版本化线性插值查算（超范围不外推）。

技术栈：FastAPI + SQLite（WAL）+ 纯 Python 实现的加权 PAVA，无第三方
数值计算依赖；Docker Compose 一键启动。

## 1. 拟合规则

给定按水位升序的固定测点 `(level_i, measured_i, weight_i, approved_i)`：

* 水位为互异整数厘米，至少两点；实测库容为非负整数，权重为正整数；
* 拟合曲线 `fitted_i` 随水位**非降**；
* 核定点（`approved=true`）拟合值**严格等于实测值**；
* 在此约束下最小化加权平方误差
  `SSE = Σ weight_i × (fitted_i − measured_i)²`。

算法（`app/fitting.py`）：核定点把序列切成若干自由区间，每个区间独立做
带盒约束的加权保序回归（PAVA），上下界来自相邻锚点值；无锚点时退化为
普通加权 PAVA。块均值的比较使用整数交叉相乘，避免浮点判断不一致。
若相邻核定点的实测值随水位下降，约束无解，抛 `AnchorConflict`，
整批退回。

## 2. 勘误与版本

* 水位集合在导入后固定，勘误只能修改已有水位的库容、权重、核定标记。
* 每批勘误在**单条写事务**内完成：更新测点 → 重算 → 写入不可变新版本
  → 切换 `active_version`。任何校验失败（未知水位、核定矛盾等）均回滚，
  当前已发布曲线不受影响。
* 回执 `changed_segments` 列出**至少一端拟合值发生变化**的所有相邻水位
  段，按**未舍入**的存储值逐点比较（SQLite REAL / Python float 直接判等）。
* SQLite 开启 WAL：重算（写）期间查算（读）不阻塞，读请求始终命中同一
  条已发布曲线，并在响应中返回版号 `version`。
* 查算在当前版本曲线的相邻测点间线性插值；水位超出曲线范围返回
  `422`，**绝不外推**。

## 3. 目录结构

```
app/
  fitting.py   # 加权保序回归 + 锚点约束 + 变更段计算
  db.py        # SQLite 表结构、事务、版本发布、插值查算
  main.py      # FastAPI 路由与入参校验
tests/         # pytest：算法单测（含暴力最优对照）、API 端到端测试
examples/      # 可直接调用的样例（curl / Python 标准库）
Dockerfile
docker-compose.yml
requirements.txt
```

## 4. 启动方式

### Docker Compose（推荐）

```bash
docker compose up --build
# 服务监听 http://127.0.0.1:8000，数据持久化在卷 reservoir-data
# 交互式文档：http://127.0.0.1:8000/docs
```

### 本机直接运行

```bash
pip install -r requirements.txt
mkdir -p data
RESERVOIR_DB=./data/reservoir.db uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 5. 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET  | `/health` | 健康检查与当前版号 |
| POST | `/points/import` | 首次导入固定测点集（≥2 点、水位互异），发布版本 1 |
| GET  | `/points` | 查看当前测点属性 |
| POST | `/points/corrections` | 批量勘误，发布新版本并回执变更段 |
| GET  | `/curves/active` | 当前已发布曲线 |
| GET  | `/curves/{version}` | 历史版本曲线 |
| GET  | `/capacity?level=170` | 线性插值查库容，返回版号；超范围 422 |

## 6. 可调用样例

服务启动后另开终端：

```bash
# curl 版（样例数据在 examples/ 下）
bash examples/demo.sh

# 或 Python 标准库版（无需安装额外依赖）
python examples/demo.py
# 自定义地址：BASE_URL=http://localhost:8000 python examples/demo.py
```

典型勘误请求：

```bash
curl -sS -X POST http://127.0.0.1:8000/points/corrections \
  -H 'Content-Type: application/json' \
  -d '{"corrections":[
        {"level":140,"measured":1700,"weight":4,"approved":false},
        {"level":160,"measured":2100,"weight":3,"approved":true}
      ]}'
```

回执示例（只列受影响段，含变更前后未舍入拟合值）：

```json
{
  "old_version": 1,
  "new_version": 2,
  "applied_levels": [140, 160],
  "changed_segments": [
    {"level_from": 100, "level_to": 120,
     "fitted_from_before": 1000.0, "fitted_to_before": 1366.6666666666667,
     "fitted_from_after": 1000.0, "fitted_to_after": 1400.0}
  ],
  "segment_count": 3
}
```

核定矛盾时整批退回（HTTP 409），原曲线版号不变：

```json
{"detail": "核定点水位 180cm 库容 2600 高于水位 240cm 库容 900，核定值随水位下降，曲线约束无解"}
```

## 7. 自测

```bash
pip install pytest httpx
python -m pytest
```

* 算法测试：手算 PAVA、锚点钳制、矛盾检测、200 组随机单调性/KKT 校验、
  150 组小规模随机用例与**全分区枚举暴力最优解**对照、1 万点性能。
* API 测试：入参校验、导入、勘误回执、冲突回滚后曲线与测点不变、
  插值边界、超范围拒绝、版号切换、历史版本可读。
* 并发自测：读线程持续查算、写线程连续勘误（含冲突批），读请求零失败。

## 8. 未完成项 / 已知边界

* 本环境未安装 Docker 守护进程，镜像未实际构建；已校验 compose YAML
  与 Dockerfile 语法，并以本机 uvicorn 完成全部功能与并发验证。
* 历史版本曲线会持续累积（满足可追溯诉求），暂无版本清理/归档接口。
* 服务为单库单实例；多实例部署需把 SQLite 换为外部数据库或加写锁协调。
* 查算入参水位限定为整数厘米（与题设一致），未提供小数水位输入。
