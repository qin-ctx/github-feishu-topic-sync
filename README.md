# GitHub 飞书话题同步 Action

一个用于将 GitHub `Issue` / `Pull Request` 事件同步到飞书群话题的 GitHub Action。

它的目标不是“每个事件发一条散乱消息”，而是：
- 一个 GitHub `Issue` 对应飞书里一个话题
- 一个 GitHub `PR` 对应飞书里一个话题
- 后续评论、Review、关闭、合并，继续回复到同一个飞书话题里

## 方案概览

这不是常驻服务，而是基于 `GitHub Actions` 运行：

- GitHub 事件触发 workflow
- workflow 调用本 Action
- Action 调用飞书开放平台 API
- Redis 保存 `GitHub 对象 -> 飞书根消息 message_id` 映射

因此你不需要单独部署 webhook 服务，也不需要维护公网入口。

## 能做什么

当前支持这些事件：

- `issues.opened`
- `issues.closed`
- `issue_comment.created`
- `pull_request.opened`
- `pull_request.closed`
- `pull_request_review.submitted`
- `pull_request_review_comment.created`

同步行为如下：

- `Issue opened` / `PR opened`
  - 在飞书群内创建一条根卡片消息，作为该对象的话题入口
- `Issue comment`
  - 回复到对应 `Issue` 的飞书话题中
- `PR review`
  - 回复到对应 `PR` 的飞书话题中
- `PR review comment`
  - 回复到对应 `PR` 的飞书话题中
- `Issue closed` / `PR closed` / `PR merged`
  - 更新根卡片状态
  - 再追加一条线程内状态变更回复

## 为什么需要 Redis

要想把后续事件回复到同一个飞书话题里，系统必须记住：

`repo + kind + number -> Feishu root message_id`

本 Action 用 Redis 保存这个映射，同时也用 Redis 做去重，避免 GitHub 重试导致重复发消息。

使用的 key 形如：

- `github:feishu:thread:{repo}:{kind}:{number}`
- `github:feishu:event:{event_id}`

## 前置条件

你需要准备下面几样东西：

1. 一个飞书自建应用
2. 应用里启用 Bot，并把 Bot 加入目标飞书群
3. 一个 GitHub Actions 可访问的 Redis
4. 目标 GitHub 仓库的 Actions secrets

## 飞书侧配置

### 1. 创建飞书应用

打开飞书开放平台：

`https://open.feishu.cn/app`

创建一个“自建应用”。

### 2. 启用 Bot

在应用中启用 Bot 功能。

### 3. 开通所需能力

这套 Action 会用到以下能力：

- 获取 tenant access token
- 发送消息
- 回复消息
- 更新消息卡片

也就是说，应用至少要具备 IM 消息相关权限，能做到：

- 创建消息
- 回复消息
- 更新卡片消息

### 4. 发布应用

把应用发布到你所在租户内。

### 5. 将 Bot 加入目标群

把这个飞书应用的 Bot 拉进你想接收通知的群。

### 6. 记录以下信息

你后面需要用到：

- `App ID`
- `App Secret`
- 目标群的 `chat_id`

## Redis 侧配置

只要是 GitHub Actions runner 能访问到的标准 Redis 都可以。

例如：

- `redis://default:password@host:6379/0`
- `rediss://default:password@host:6379/0`

注意：

- 如果 Redis 只在内网，GitHub 官方托管 runner 默认连不上
- 这种情况下要么开放公网访问并做好安全控制
- 要么使用 self-hosted runner

## GitHub 仓库侧配置

在目标仓库中进入：

`Settings -> Secrets and variables -> Actions`

新增以下 secrets：

- `FEISHU_APP_ID`
- `FEISHU_APP_SECRET`
- `FEISHU_CHAT_ID`
- `REDIS_URL`

## 在目标仓库中如何使用

在目标仓库里新建一个 workflow，例如：

```yaml
name: GitHub -> 飞书话题同步

on:
  issues:
    types: [opened, closed]
  issue_comment:
    types: [created]
  pull_request:
    types: [opened, closed]
  pull_request_review:
    types: [submitted]
  pull_request_review_comment:
    types: [created]

permissions:
  contents: read

jobs:
  sync-to-feishu:
    if: ${{ github.event.sender.type != 'Bot' }}
    runs-on: ubuntu-24.04
    concurrency:
      group: feishu-topic-sync-${{ github.repository }}-${{ github.event.pull_request.number || github.event.issue.number || github.event.number || github.run_id }}
      cancel-in-progress: false

    steps:
      - name: 同步 GitHub 事件到飞书话题
        uses: YOUR_GITHUB_USERNAME/github-feishu-topic-sync@main
        with:
          feishu_app_id: ${{ secrets.FEISHU_APP_ID }}
          feishu_app_secret: ${{ secrets.FEISHU_APP_SECRET }}
          feishu_chat_id: ${{ secrets.FEISHU_CHAT_ID }}
          redis_url: ${{ secrets.REDIS_URL }}
```

仓库里也附带了示例文件：

[examples/workflows/feishu-topic-sync.yml](./examples/workflows/feishu-topic-sync.yml)

## 消息展示内容

根卡片会尽量保留 GitHub 上的关键信息，包括：

- 标题
- 类型（Issue / PR）
- 状态（Open / Closed / Merged）
- 作者
- 仓库名
- 更新时间
- GitHub 链接
- 正文内容

线程内回复会展示：

- 事件类型
- 操作人
- 时间
- 对应评论 / Review / 状态变更内容
- GitHub 原始链接

## Markdown 处理策略

GitHub Markdown 和飞书卡片渲染能力并不完全一致，所以这里做了适配：

- 常见标题、列表、引用、链接尽量保留
- 图片会降级成链接
- HTML 注释会去掉
- 飞书不支持或不稳定的语法会降级成普通文本

这意味着显示会尽量接近 GitHub，但不是严格无损还原。

## 适用场景

适合下面这种诉求：

- 想把 GitHub 开发动态同步到飞书群
- 不想每次都发一条新的散乱消息
- 想围绕同一个 `Issue` / `PR` 在飞书里形成连续上下文
- 不想单独维护一个 webhook 服务

## 不适合的场景

下面这些目前不在这个 Action 的范围内：

- 飞书回复回写 GitHub
- 多个飞书群动态路由
- 非 GitHub Actions 运行模式
- 超复杂的消息模板系统
- 审计后台 / 管理后台

## 本地开发

运行测试：

```bash
python -m pytest
```

做语法检查：

```bash
python -m py_compile src/github_feishu_topic_sync/sync.py
```

## 仓库结构

```text
.
├── action.yml
├── examples/workflows/feishu-topic-sync.yml
├── src/github_feishu_topic_sync/sync.py
└── tests/test_sync.py
```

## 最小接入步骤

如果你要尽快跑起来，最短路径就是：

1. 创建飞书自建应用
2. 启用 Bot，并把 Bot 加进目标群
3. 准备 Redis
4. 在 GitHub 仓库里配置 4 个 secrets
5. 新增 workflow 引用本 Action
6. 新建一个测试 Issue
7. 看飞书群里是否出现对应话题
8. 再回复这个 Issue，确认是否在同一话题中续回

## 许可证

Apache-2.0
