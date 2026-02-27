import sqlite3
import logging
from logging.handlers import RotatingFileHandler
import os
from fastapi import FastAPI, Request, Form
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
import uvicorn

# 配置日志系统
LOG_DIR = "logs"
LOG_FILE = os.path.join(LOG_DIR, "admin.log")

# 确保日志目录存在
if not os.path.exists(LOG_DIR):
    os.makedirs(LOG_DIR)

# 配置日志系统
logger = logging.getLogger("admin")
logger.setLevel(logging.INFO)

# 控制台输出
console_handler = logging.StreamHandler()
console_handler.setLevel(logging.INFO)
console_formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
console_handler.setFormatter(console_formatter)

# 文件输出（自动分割）
file_handler = RotatingFileHandler(
    LOG_FILE,
    maxBytes=10 * 1024 * 1024,  # 10MB
    backupCount=5  # 保留5个备份
)
file_handler.setLevel(logging.INFO)
file_formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
file_handler.setFormatter(file_formatter)

# 清除现有处理器
for handler in logger.handlers[:]:
    logger.removeHandler(handler)

# 添加新处理器
logger.addHandler(console_handler)
logger.addHandler(file_handler)

app = FastAPI()
templates = Jinja2Templates(directory=".")
DB_PATH = "videos.db"

# 数据库连接函数
def get_db_connection():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

@app.get("/", response_class=HTMLResponse)
async def root(request: Request):
    conn = get_db_connection()
    cursor = conn.cursor()
    
    # 获取所有记录
    cursor.execute("SELECT * FROM videos ORDER BY chat_id")
    records = cursor.fetchall()
    
    # 获取统计数据
    cursor.execute("SELECT COUNT(*) as total FROM videos")
    total_count = cursor.fetchone()["total"]
    
    cursor.execute("SELECT chat_id, COUNT(*) as count FROM videos GROUP BY chat_id")
    chat_stats = cursor.fetchall()
    
    # 获取风控数据
    cursor.execute("SELECT * FROM risk_control ORDER BY violation_count DESC")
    risk_records = cursor.fetchall()
    
    # 获取违规统计
    cursor.execute("SELECT COUNT(*) as total_violations FROM risk_control WHERE violation_count > 0")
    total_violations = cursor.fetchone()["total_violations"]
    
    cursor.execute("SELECT COUNT(*) as blacklisted FROM risk_control WHERE is_blacklisted = 1")
    blacklisted_count = cursor.fetchone()["blacklisted"]
    
    conn.close()
    
    return templates.TemplateResponse("admin.html", {
        "request": request,
        "records": records,
        "total_count": total_count,
        "chat_stats": chat_stats,
        "risk_records": risk_records,
        "total_violations": total_violations,
        "blacklisted_count": blacklisted_count
    })

@app.post("/delete", response_class=HTMLResponse)
async def delete_record(request: Request, chat_id: str = Form(...), file_unique_id: str = Form(...)):
    logger.info(f"尝试删除记录: chat_id={chat_id}, file_unique_id={file_unique_id}")
    
    conn = get_db_connection()
    cursor = conn.cursor()
    
    try:
        cursor.execute("DELETE FROM videos WHERE chat_id = ? AND file_unique_id = ?", (chat_id, file_unique_id))
        conn.commit()
        logger.info(f"记录删除成功: chat_id={chat_id}, file_unique_id={file_unique_id}")
    except Exception as e:
        logger.error(f"记录删除失败: {str(e)}")
    finally:
        conn.close()
    
    # 重定向回首页
    return await root(request)

@app.post("/delete_all", response_class=HTMLResponse)
async def delete_all_records(request: Request):
    logger.info("尝试删除所有记录")
    
    conn = get_db_connection()
    cursor = conn.cursor()
    
    try:
        cursor.execute("DELETE FROM videos")
        conn.commit()
        logger.info("所有记录删除成功")
    except Exception as e:
        logger.error(f"删除所有记录失败: {str(e)}")
    finally:
        conn.close()
    
    # 重定向回首页
    return await root(request)

@app.get("/api/data")
async def get_api_data():
    conn = get_db_connection()
    cursor = conn.cursor()
    
    # 获取所有记录
    cursor.execute("SELECT * FROM videos ORDER BY chat_id")
    records = [dict(row) for row in cursor.fetchall()]
    
    # 获取统计数据
    cursor.execute("SELECT COUNT(*) as total FROM videos")
    total_count = cursor.fetchone()["total"]
    
    # 获取违规统计
    cursor.execute("SELECT COUNT(*) as total_violations FROM risk_control WHERE violation_count > 0")
    total_violations = cursor.fetchone()["total_violations"]
    
    cursor.execute("SELECT COUNT(*) as blacklisted FROM risk_control WHERE is_blacklisted = 1")
    blacklisted_count = cursor.fetchone()["blacklisted"]
    
    # 获取风控数据
    cursor.execute("SELECT * FROM risk_control ORDER BY violation_count DESC")
    risk_records = [dict(row) for row in cursor.fetchall()]
    
    # 获取最近7天的统计数据
    from datetime import datetime, timedelta
    end_date = datetime.now().strftime("%Y-%m-%d")
    start_date = (datetime.now() - timedelta(days=6)).strftime("%Y-%m-%d")
    
    cursor.execute("""
    SELECT 
        date, 
        SUM(media_count) as total_media, 
        SUM(request_count) as total_requests, 
        SUM(violation_count) as total_violations
    FROM statistics 
    WHERE date BETWEEN ? AND ? 
    GROUP BY date 
    ORDER BY date
    """, (start_date, end_date))
    recent_stats = [dict(row) for row in cursor.fetchall()]
    
    conn.close()
    
    return {
        "records": records,
        "total_count": total_count,
        "total_violations": total_violations,
        "blacklisted_count": blacklisted_count,
        "risk_records": risk_records,
        "recent_stats": recent_stats
    }

@app.get("/api/report/daily/{date}")
async def get_daily_report(date: str):
    conn = get_db_connection()
    cursor = conn.cursor()
    
    cursor.execute("SELECT * FROM statistics WHERE date = ? ORDER BY chat_id", (date,))
    report = [dict(row) for row in cursor.fetchall()]
    
    conn.close()
    return report

@app.get("/api/report/weekly")
async def get_weekly_report():
    conn = get_db_connection()
    cursor = conn.cursor()
    
    from datetime import datetime, timedelta
    end_date = datetime.now().strftime("%Y-%m-%d")
    start_date = (datetime.now() - timedelta(days=6)).strftime("%Y-%m-%d")
    
    cursor.execute("""
    SELECT 
        chat_id, 
        SUM(media_count) as total_media, 
        SUM(request_count) as total_requests, 
        SUM(violation_count) as total_violations
    FROM statistics 
    WHERE date BETWEEN ? AND ? 
    GROUP BY chat_id 
    ORDER BY total_media DESC
    """, (start_date, end_date))
    report = [dict(row) for row in cursor.fetchall()]
    
    conn.close()
    return report

@app.post("/api/unmute")
async def unmute_user(user_id: str = Form(...), chat_id: str = Form(...)):
    conn = get_db_connection()
    cursor = conn.cursor()
    
    try:
        # 重置用户的禁言状态
        cursor.execute("""
        UPDATE risk_control 
        SET mute_until = 0, 
            violation_count = violation_count - 1
        WHERE user_id = ? AND chat_id = ?
        """, (user_id, chat_id))
        conn.commit()
        logger.info(f"用户 {user_id} 在聊天 {chat_id} 的禁言已解除")
        return {"success": True}
    except Exception as e:
        logger.error(f"解除禁言失败: {str(e)}")
        return {"success": False, "error": str(e)}
    finally:
        conn.close()

@app.post("/api/remove_blacklist")
async def remove_from_blacklist(user_id: str = Form(...), chat_id: str = Form(...)):
    conn = get_db_connection()
    cursor = conn.cursor()
    
    try:
        # 从黑名单中移除用户
        cursor.execute("""
        UPDATE risk_control 
        SET is_blacklisted = 0, 
            violation_count = 0
        WHERE user_id = ? AND chat_id = ?
        """, (user_id, chat_id))
        conn.commit()
        logger.info(f"用户 {user_id} 在聊天 {chat_id} 已从黑名单中移除")
        return {"success": True}
    except Exception as e:
        logger.error(f"从黑名单中移除用户失败: {str(e)}")
        return {"success": False, "error": str(e)}
    finally:
        conn.close()

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8001)