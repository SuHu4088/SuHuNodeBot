# SuHuNodeBot

一个基于Telegram的视频去重机器人，用于识别并删除重复的视频内容。

## 功能特性

- 自动检测并删除重复的视频文件
- 支持视频、音频、文档、图片、动图等多种媒体类型
- 使用PostgreSQL数据库存储已处理的视频信息
- 通过SOCKS5代理连接Telegram API
- 增强的文件验证机制（基于SHA256哈希值）
- 记录文件元数据（文件名、大小、来源群组/用户）
- 多群组隔离管理
- 只在指定群组中启用自动删除
- 自动转发新文件到私密频道/备份群
- 批量管理命令 (/stats /clear /backup)
- 详细的操作日志和统计报告
- 每日/每周统计报表生成

## 项目结构

```
.
├── bot.py          # 主程序文件
├── README.md       # 本文档
└── videos.db       # PostgreSQL数据库（首次运行时自动创建）
```

## 安装与使用

### 环境要求

- Python 3.7+
- PostgreSQL数据库
- Telegram Bot Token
- SOCKS5 代理服务器

### 安装依赖

```bash
pip install python-telegram-bot psycopg2-binary
```

### 配置

在 `bot.py` 文件中配置以下参数：

```python
TOKEN = "你的Telegram Bot Token"
PROXY_URL = "socks5://127.0.0.1:57833"
DB_CONFIG = {
    "host": "localhost",
    "database": "videos_db",
    "user": "postgres",
    "password": "your_password",
    "port": "5432"
}
# 白名单群组列表（留空表示所有群组都启用）
WHITELISTED_CHATS = []  # 例如: [-1001234567890, -1009876543210]
# 私密频道ID（用于转发新文件）
PRIVATE_CHANNEL_ID = None  # 例如: -1001234567890
```

### 运行

```bash
python bot.py
```

## 工作原理

1. 监听Telegram群组中的媒体消息（视频、音频、文档、图片、动图）
2. 提取媒体的唯一标识符(file_unique_id)和元数据
3. 检查数据库中是否已存在该标识符
4. 如果已存在，则删除该消息（防止重复）
5. 如果不存在，则将标识符和元数据存入数据库
6. 使用SHA256哈希值作为第二层验证机制，防止file_unique_id异常失效
7. 新媒体文件可转发到指定私密频道

## 数据库表结构

`videos` 表包含以下字段：
- `id`: 自增主键
- `file_unique_id`: 文件唯一ID
- `file_hash`: 文件SHA256哈希值
- `filename`: 文件名
- `file_size`: 文件大小
- `source_chat`: 来源群组ID
- `source_user`: 发送用户ID
- `created_at`: 记录创建时间
- `media_type`: 媒体类型

`deletion_logs` 表包含以下字段：
- `id`: 自增主键
- `video_id`: 关联的视频记录ID
- `source_chat`: 删除来源群组ID
- `source_user`: 删除来源用户ID
- `reason`: 删除原因
- `deleted_at`: 删除时间

## 命令说明

- `/stats` - 查看统计信息
- `/clear` - 清空数据库
- `/backup` - 备份数据

## 注意事项

- 首次运行时会自动创建PostgreSQL数据库和表
- 请确保数据库配置正确且具有访问权限
- 该机器人仅在指定群组中启用自动删除功能
- 通过双重验证机制提高去重准确性
- 可设置私密频道自动转发新文件

## 贡献

欢迎提交Issue和Pull Request来改进本项目。