---
title: Sub2API 项目 Wiki
description: Sub2API AI API 网关的开发、运行和接口知识入口
updated: 2026-12-20
owner: project
---

# Sub2API 项目 Wiki

Sub2API 是面向订阅配额分发和管理的 AI API 网关，负责 API Key 鉴权、上游账号与渠道调度、请求转发、用量计费、并发/速率限制和管理面板。

## SSOT 与边界

- 运行入口和命令：README、DEV_GUIDE、Makefile、backend/Makefile、frontend/package.json。
- 后端启动/依赖：backend/cmd/server/main.go、wire_gen.go。
- HTTP 路由：backend/internal/server/router.go、routes/**。
- 配置：backend/internal/config/config.go 与部署样例。
- 迁移：backend/internal/repository/migrations_runner.go、migration_plan.go、backend/migrations/*.sql。
- 前端：frontend/src/main.ts、router、api、views、components。
- 过程证据在 .spec/changes/**，长期知识在 .wiki/**；不要把凭据写入 Wiki。

## 按任务导航

- [快速上手](./01-快速上手/INDEX.md)
- [开发指南](./02-开发指南/INDEX.md)
- [模块指南](./03-模块指南/INDEX.md)
- [对外方法](./04-对外方法/INDEX.md)
- [文档约定](./00-文档约定/INDEX.md)

## 按模块导航

- [后端请求链路](./03-模块指南/01-后端请求链路.md)
- [分组模型白名单拒绝记录](./03-模块指南/01-后端请求链路.md#分组模型白名单拒绝记录)
- [前端管理面板](./03-模块指南/02-前端管理面板.md)
- [网关与上游](./03-模块指南/03-网关与上游.md)
- [用户默认分组倍率与跨实例一致性](./03-模块指南/03-网关与上游.md#用户默认倍率保存与跨实例一致性)
- [数据与任务](./03-模块指南/04-数据与任务.md)
- [分叉扩展与兼容性](./03-模块指南/05-分叉扩展与兼容性.md)
- [OpenAI OAuth 账号代理组](./03-模块指南/09-OpenAI-OAuth账号代理组.md)
- [发布与协调恢复](./03-模块指南/10-发布与协调恢复.md)
- [插件宿主与原生管理页](./03-模块指南/11-插件宿主与原生管理页.md)
- [OpenAI 模型分布可信探针](./03-模块指南/12-OpenAI-Sol分布可信探针.md)
- [跨平台上游可信度探针](./03-模块指南/17-跨平台上游可信度探针.md)
- [用户资金汇总与开票标注](./03-模块指南/13-用户资金汇总与开票标注.md)
- [上游缓存保护](./03-模块指南/14-上游缓存保护.md)
- [上游账号表刷新与质量统计](./03-模块指南/15-上游账号表刷新与质量统计.md)
- [自适应上游调度](./03-模块指南/18-自适应上游调度.md)
- [可选图片工具与分组策略](./03-模块指南/16-可选图片工具与分组策略.md)
- [近 30 天消费阶梯费率](./03-模块指南/06-用户活动与奖励.md#近-30-天消费阶梯费率)

## 维护入口

新成员从快速上手开始；修改代码前阅读开发指南；路由/API 变更核对对外方法；Wiki 变更遵循 SpecWiki Lite workflow 并通过 strict validate。
