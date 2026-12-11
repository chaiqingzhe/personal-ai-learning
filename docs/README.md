# 文档导航

## 从这里开始

| 文档 | 用途 | 适合谁 |
|---|---|---|
| **[QUICKSTART.md](QUICKSTART.md)** | 5 分钟启动、环境配置、常用命令、开发约定 | **所有新开发者第一站** |
| **[API_REFERENCE.md](API_REFERENCE.md)** | 全部 API 端点速查（按模块分组，含鉴权标记） | 前后端联调 |
| **[KNOWN_LIMITATIONS.md](KNOWN_LIMITATIONS.md)** | 已知未就绪项：安全、空转能力、闭环缺口 | 想了解真实状态 / 找入手点 |
| **[BUILD_DB_QUESTIONBANK_LIBRARY.md](BUILD_DB_QUESTIONBANK_LIBRARY.md)** | 建库 / 题库 / 资料库 / 检索的搭建与验收（配套 [examples/](examples/)） | 想灌内容、接解析、跑检索 |
| **[../deploy/README.md](../deploy/README.md)** | 部署模板占位符替换说明 | 部署到服务器 |

## 核心规约（当前有效）

| 文档 | 内容 |
|---|---|
| [CONTRACTS.md](CONTRACTS.md) | 模块间契约、错误码、证据链约定 |
| [DOMAIN_MAP.md](DOMAIN_MAP.md) | 领域模型映射、数据口径 |
| [MODULE_GUIDE.md](MODULE_GUIDE.md) | 后端新增模块指南 |
| [MODULE_GUIDE_FRONTEND.md](MODULE_GUIDE_FRONTEND.md) | 前端新增模块指南 |
| [INTEGRATIONS.md](INTEGRATIONS.md) | LLM 网关、Redis、解析供应商集成 |

---

## ⚠️ 历史快照文档（阅读注意）

以下文档记录的是**作者个人服务器在某个历史时间点的状态**，是开发过程档案，不是当前状态的证明。它们中的模块数、表数、迁移版本、前端产物哈希等数字**已经过时**（例如写着 15 模块/61 表/head 005，而实际是 16 模块/64 表/head 006）。遇到与代码或 QUICKSTART 矛盾时，**以代码为准**。

```
FINAL_STATUS.md          VERIFICATION.md          GAP_ANALYSIS.md
RELEASE_CHECKLIST.md     DEPLOY_PI.md             SPEC_INDEX.md
CONFORMANCE.md           audits/*                 research/*
```

其中 `audits/` 下的审计文档按主题（backend-core、frontend、oss-utilization、ux-bugs、deadcode 等）记录了多轮发现，部分问题已修、部分仍未修——当前仍成立的未修项已汇总到 [KNOWN_LIMITATIONS.md](KNOWN_LIMITATIONS.md)。

`项目书/` 下的 v2.4 项目书是产品设计蓝图，描述了完整愿景；其中"复用开源算法库"等章节与当前实现有出入，请以 KNOWN_LIMITATIONS 为准。
