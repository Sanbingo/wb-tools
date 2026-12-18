from fastapi import APIRouter, Depends, Query, Form, HTTPException, UploadFile, File
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, desc, cast, Date, delete
from datetime import datetime, timedelta
from typing import Optional
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from passlib.hash import bcrypt
from jose import jwt, JWTError
from pydantic import BaseModel
import io, os, uuid, glob, tempfile, httpx, unicodedata, asyncio
from urllib.parse import quote

from ..database import get_db
from ..models import Sale, Order, Stock, DailySummary, SyncLog, UploadedReport, User, InventoryItem, InventoryLog, Box, BoxItem, Store, InboundWaybill, InboundItem, DeliveryPlan, DeliveryPlanBox, DeliveryPlanItem, DeliveryPlanFile, ProductLabel, HonestyLabel
from ..services.wb_service import WBService
from ..config import settings

router = APIRouter(prefix="/api/v1")
security = HTTPBearer(auto_error=False)

JWT_SECRET = "wb-tools-secret-key-2024"
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_HOURS = 24


class LoginRequest(BaseModel):
    username: str
    password: str


def create_token(username: str) -> str:
    expire = datetime.utcnow() + timedelta(hours=JWT_EXPIRE_HOURS)
    return jwt.encode({"sub": username, "exp": expire}, JWT_SECRET, algorithm=JWT_ALGORITHM)


async def get_current_user(credentials: Optional[HTTPAuthorizationCredentials] = Depends(security)) -> str:
    if credentials is None:
        raise HTTPException(status_code=401, detail="未登录")
    try:
        payload = jwt.decode(credentials.credentials, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        return payload["sub"]
    except JWTError:
        raise HTTPException(status_code=401, detail="登录已过期，请重新登录")


@router.post("/auth/login")
async def login(req: LoginRequest, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(User).where(User.username == req.username))
    user = result.scalar_one_or_none()
    if not user or not bcrypt.verify(req.password, user.password_hash):
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    token = create_token(user.username)
    return {"token": token, "username": user.username}


@router.get("/auth/verify")
async def verify(username: str = Depends(get_current_user)):
    return {"valid": True, "username": username}


# ── Sync ──────────────────────────────────────────────

@router.post("/sync/all")
async def sync_all(db: AsyncSession = Depends(get_db)):
    """Sync all data from WB API."""
    service = WBService(db, settings.wb_api_token)
    results = {}
    
    results["sales"] = await service.sync_sales()
    results["orders"] = await service.sync_orders()
    results["stocks"] = await service.sync_stocks()
    
    return results


@router.post("/sync/sales")
async def sync_sales(
    date_from: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    service = WBService(db, settings.wb_api_token)
    return await service.sync_sales(date_from)


@router.post("/sync/orders")
async def sync_orders(
    date_from: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    service = WBService(db, settings.wb_api_token)
    return await service.sync_orders(date_from)


@router.post("/sync/stocks")
async def sync_stocks(db: AsyncSession = Depends(get_db)):
    service = WBService(db, settings.wb_api_token)
    return await service.sync_stocks()


@router.post("/sync/summary")
async def sync_summary(date: str, db: AsyncSession = Depends(get_db)):
    service = WBService(db, settings.wb_api_token)
    return await service.calculate_daily_summary(date)


# ── Dashboard ─────────────────────────────────────────

@router.get("/dashboard")
async def get_dashboard(db: AsyncSession = Depends(get_db)):
    """Get dashboard key metrics."""
    today = datetime.utcnow().date()
    month_start = today.replace(day=1)
    
    # Today's stats from daily summaries
    today_summary = await db.execute(
        select(DailySummary).where(cast(DailySummary.date, Date) == today)
    )
    today_data = today_summary.scalar_one_or_none()
    
    # This month's stats
    month_summary = await db.execute(
        select(
            func.sum(DailySummary.total_sales).label("month_sales"),
            func.sum(DailySummary.total_for_pay).label("month_for_pay"),
            func.sum(DailySummary.total_orders).label("month_orders"),
            func.sum(DailySummary.total_commission).label("month_commission"),
            func.sum(DailySummary.total_cancelled).label("month_cancelled"),
        ).where(cast(DailySummary.date, Date) >= month_start)
    )
    month_data = month_summary.one()
    
    # Total stock value
    stock_query = await db.execute(
        select(func.sum(Stock.quantity * Stock.price).label("stock_value"),
               func.sum(Stock.quantity).label("total_quantity"))
    )
    stock_data = stock_query.one()
    
    # Recent sales trend (last 7 days)
    seven_days_ago = today - timedelta(days=7)
    trend_query = await db.execute(
        select(
            DailySummary.date,
            DailySummary.total_sales,
            DailySummary.total_for_pay,
            DailySummary.total_orders,
        ).where(
            cast(DailySummary.date, Date) >= seven_days_ago
        ).order_by(DailySummary.date)
    )
    trend = trend_query.all()
    
    return {
        "today": {
            "sales": round(today_data.total_sales, 2) if today_data else 0,
            "for_pay": round(today_data.total_for_pay, 2) if today_data else 0,
            "orders": today_data.total_orders if today_data else 0,
            "commission": round(today_data.total_commission, 2) if today_data else 0,
            "cancelled": today_data.total_cancelled if today_data else 0,
        } if today_data else {},
        "this_month": {
            "sales": round(month_data.month_sales or 0, 2),
            "for_pay": round(month_data.month_for_pay or 0, 2),
            "orders": int(month_data.month_orders or 0),
            "commission": round(month_data.month_commission or 0, 2),
            "cancelled": int(month_data.month_cancelled or 0),
        },
        "stocks": {
            "total_value": round(stock_data.stock_value or 0, 2),
            "total_quantity": int(stock_data.total_quantity or 0),
        },
        "trend": [
            {
                "date": r.date.strftime("%Y-%m-%d") if r.date else "",
                "sales": round(r.total_sales, 2),
                "for_pay": round(r.total_for_pay, 2),
                "orders": r.total_orders,
            }
            for r in trend
        ],
    }


# ── Sales ─────────────────────────────────────────────

@router.get("/sales")
async def list_sales(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    nm_id: Optional[int] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    query = select(Sale).order_by(desc(Sale.date))
    
    if date_from:
        query = query.where(Sale.date >= datetime.strptime(date_from, "%Y-%m-%d"))
    if date_to:
        query = query.where(Sale.date <= datetime.strptime(date_to, "%Y-%m-%d") + timedelta(days=1))
    if nm_id:
        query = query.where(Sale.nm_id == nm_id)
    
    # Count
    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar()
    
    # Paginate
    query = query.offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(query)
    sales = result.scalars().all()
    
    return {
        "items": [
            {
                "id": s.id,
                "sale_id": s.sale_id,
                "date": s.date.strftime("%Y-%m-%dT%H:%M:%S") if s.date else "",
                "supplier_article": s.supplier_article,
                "nm_id": s.nm_id,
                "barcode": s.barcode,
                "category": s.category,
                "subject": s.subject,
                "total_price": s.total_price,
                "discount_percent": s.discount_percent,
                "for_pay": s.for_pay,
                "finished_price": s.finished_price,
                "warehouse_name": s.warehouse_name,
            }
            for s in sales
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


# ── Orders ────────────────────────────────────────────

@router.get("/orders")
async def list_orders(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    is_cancel: Optional[bool] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    query = select(Order).order_by(desc(Order.date))
    
    if date_from:
        query = query.where(Order.date >= datetime.strptime(date_from, "%Y-%m-%d"))
    if date_to:
        query = query.where(Order.date <= datetime.strptime(date_to, "%Y-%m-%d") + timedelta(days=1))
    if is_cancel is not None:
        query = query.where(Order.is_cancel == is_cancel)
    
    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar()
    
    query = query.offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(query)
    orders = result.scalars().all()
    
    return {
        "items": [
            {
                "id": o.id,
                "date": o.date.strftime("%Y-%m-%dT%H:%M:%S") if o.date else "",
                "supplier_article": o.supplier_article,
                "nm_id": o.nm_id,
                "barcode": o.barcode,
                "total_price": o.total_price,
                "discount_percent": o.discount_percent,
                "finished_price": o.finished_price,
                "is_cancel": o.is_cancel,
                "warehouse_name": o.warehouse_name,
                "region_name": o.region_name,
            }
            for o in orders
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


# ── Stocks ────────────────────────────────────────────

@router.get("/stocks")
async def list_stocks(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    warehouse: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    query = select(Stock).order_by(desc(Stock.quantity_full * Stock.price))
    
    if warehouse:
        query = query.where(Stock.warehouse_name == warehouse)
    
    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar()
    
    query = query.offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(query)
    stocks = result.scalars().all()
    
    # Group by warehouse for summary
    warehouse_data = await db.execute(
        select(
            Stock.warehouse_name,
            func.sum(Stock.quantity * Stock.price).label("warehouse_value"),
            func.sum(Stock.quantity).label("warehouse_qty"),
        ).group_by(Stock.warehouse_name)
    )
    
    return {
        "items": [
            {
                "id": s.id,
                "nm_id": s.nm_id,
                "supplier_article": s.supplier_article,
                "barcode": s.barcode,
                "warehouse_name": s.warehouse_name,
                "quantity": s.quantity,
                "in_way_to_client": s.in_way_to_client,
                "in_way_from_client": s.in_way_from_client,
                "quantity_full": s.quantity_full,
                "price": s.price,
                "total_value": round((s.quantity or 0) * (s.price or 0), 2),
                "category": s.category,
                "subject": s.subject,
            }
            for s in stocks
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "warehouses": [
            {"name": w.warehouse_name, "value": round(w.warehouse_value or 0, 2), "quantity": int(w.warehouse_qty or 0)}
            for w in warehouse_data.all()
        ],
    }


# ── Products Analysis ─────────────────────────────────

@router.get("/products/top")
async def get_top_products(
    days: int = Query(30, ge=1, le=365),
    limit: int = Query(10, ge=1, le=50),
    db: AsyncSession = Depends(get_db),
):
    """Get top products by sales."""
    since = datetime.utcnow() - timedelta(days=days)
    
    query = select(
        Sale.nm_id,
        Sale.supplier_article,
        Sale.subject,
        func.sum(Sale.total_price).label("total_revenue"),
        func.sum(Sale.for_pay).label("total_for_pay"),
        func.count(Sale.id).label("sale_count"),
        func.avg(Sale.discount_percent).label("avg_discount"),
    ).where(Sale.date >= since).group_by(
        Sale.nm_id, Sale.supplier_article, Sale.subject
    ).order_by(desc("total_revenue")).limit(limit)
    
    result = await db.execute(query)
    products = result.all()
    
    return {
        "items": [
            {
                "nm_id": p.nm_id,
                "article": p.supplier_article,
                "subject": p.subject,
                "revenue": round(p.total_revenue, 2),
                "for_pay": round(p.total_for_pay, 2),
                "sale_count": p.sale_count,
                "avg_discount": round(p.avg_discount, 1) if p.avg_discount else 0,
            }
            for p in products
        ]
    }


# ── Summary / Reports ─────────────────────────────────

@router.get("/reports/daily")
async def get_daily_reports(
    days: int = Query(30, ge=1, le=365),
    db: AsyncSession = Depends(get_db),
):
    since = datetime.utcnow().date() - timedelta(days=days)
    today = datetime.utcnow().date()
    
    query = select(DailySummary).where(
        cast(DailySummary.date, Date) >= since
    ).order_by(desc(DailySummary.date))
    
    result = await db.execute(query)
    reports = result.scalars().all()
    
    return {
        "items": [
            {
                "date": r.date.strftime("%Y-%m-%d") if r.date else "",
                "sales": round(r.total_sales, 2),
                "for_pay": round(r.total_for_pay, 2),
                "orders": r.total_orders,
                "commission": round(r.total_commission, 2),
                "cancelled": r.total_cancelled,
                "cancelled_amount": round(r.total_cancelled_amount, 2),
                "avg_discount": round(r.avg_discount, 1),
                "products": r.product_count,
            }
            for r in reports
        ]
    }


@router.get("/reports/summary")
async def get_summary_report(
    days: int = Query(30, ge=1, le=365),
    db: AsyncSession = Depends(get_db),
):
    since_date = (datetime.utcnow() - timedelta(days=days)).date()
    
    query = select(
        func.sum(DailySummary.total_sales).label("total_sales"),
        func.sum(DailySummary.total_for_pay).label("total_for_pay"),
        func.sum(DailySummary.total_commission).label("total_commission"),
        func.sum(DailySummary.total_orders).label("total_orders"),
        func.sum(DailySummary.total_cancelled).label("total_cancelled"),
        func.avg(DailySummary.avg_discount).label("avg_discount"),
    ).where(cast(DailySummary.date, Date) >= since_date)
    
    result = await db.execute(query)
    r = result.one()
    
    # Count active products
    product_count_q = await db.execute(
        select(func.count(func.distinct(Sale.nm_id)))
        .where(cast(Sale.date, Date) >= since_date)
    )
    product_count = product_count_q.scalar()
    
    return {
        "period_days": days,
        "total_sales": round(r.total_sales or 0, 2),
        "net_revenue": round(r.total_for_pay or 0, 2),
        "total_commission": round(r.total_commission or 0, 2),
        "total_orders": int(r.total_orders or 0),
        "total_cancelled": int(r.total_cancelled or 0),
        "cancel_rate": round((r.total_cancelled or 0) / max(r.total_orders or 1, 1) * 100, 1),
        "avg_discount": round(r.avg_discount or 0, 1),
        "active_products": product_count or 0,
    }


# ── Sync Logs ─────────────────────────────────────────

@router.get("/sync/logs")
async def get_sync_logs(
    limit: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    query = select(SyncLog).order_by(desc(SyncLog.id)).limit(limit)
    result = await db.execute(query)
    logs = result.scalars().all()
    
    return {
        "items": [
            {
                "id": l.id,
                "data_type": l.data_type,
                "records_count": l.records_count,
                "status": l.status,
                "error_message": l.error_message,
                "created_at": l.created_at.strftime("%Y-%m-%dT%H:%M:%S") if l.created_at else "",
            }
            for l in logs
        ]
    }


# ── Warehouse list ────────────────────────────────────

@router.get("/warehouses")
async def get_warehouses(db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(Stock.warehouse_name, func.count(Stock.id).label("count"))
        .group_by(Stock.warehouse_name)
        .order_by(Stock.warehouse_name)
    )
    return {"items": [{"name": r.warehouse_name, "count": r.count} for r in result.all()]}


# ── Report Aggregation (Weekly/Monthly) ────────────────

@router.get("/reports/aggregate")
async def get_aggregated_reports(
    year: int = Query(...),
    month: int = Query(...),
    db: AsyncSession = Depends(get_db),
):
    """Get weekly and monthly aggregated reports from API data + uploaded reports."""
    from sqlalchemy import extract
    
    # Date range for the month
    month_start = datetime(year, month, 1)
    if month == 12:
        month_end = datetime(year + 1, 1, 1)
    else:
        month_end = datetime(year, month + 1, 1)
    
    # Get daily summaries for this month
    daily_q = await db.execute(
        select(DailySummary).where(
            DailySummary.date >= month_start,
            DailySummary.date < month_end,
        ).order_by(DailySummary.date)
    )
    daily = daily_q.scalars().all()
    
    # Get uploaded reports for this month
    upload_q = await db.execute(
        select(UploadedReport).where(
            UploadedReport.period_start >= month_start,
            UploadedReport.period_start < month_end,
        ).order_by(UploadedReport.period_start)
    )
    uploads = upload_q.scalars().all()
    
    # Build weekly groups
    weeks = {}
    for d in daily:
        week_num = d.date.isocalendar()[1]
        if week_num not in weeks:
            weeks[week_num] = {
                "week_num": week_num,
                "start": None,
                "end": None,
                "sales": 0, "for_pay": 0, "commission": 0, "orders": 0, "cancelled": 0,
            }
        w = weeks[week_num]
        if w["start"] is None or d.date < w["start"]:
            w["start"] = d.date
        if w["end"] is None or d.date > w["end"]:
            w["end"] = d.date
        w["sales"] += d.total_sales or 0
        w["for_pay"] += d.total_for_pay or 0
        w["commission"] += d.total_commission or 0
        w["orders"] += d.total_orders or 0
        w["cancelled"] += d.total_cancelled or 0
    
    # Monthly totals
    month_sales = sum(d.total_sales or 0 for d in daily)
    month_for_pay = sum(d.total_for_pay or 0 for d in daily)
    month_commission = sum(d.total_commission or 0 for d in daily)
    month_orders = sum(d.total_orders or 0 for d in daily)
    month_cancelled = sum(d.total_cancelled or 0 for d in daily)
    
    # Uploaded report totals
    upload_sales = sum(u.total_sales or 0 for u in uploads)
    upload_for_pay = sum(u.total_for_pay or 0 for u in uploads)
    
    def fmt_date(dt):
        return dt.strftime("%m-%d") if dt else ""
    
    return {
        "year": year,
        "month": month,
        "weeks": [
            {
                "label": f"第{w['week_num']}周 ({fmt_date(w['start'])}~{fmt_date(w['end'])})",
                "sales": round(w["sales"], 2),
                "for_pay": round(w["for_pay"], 2),
                "commission": round(w["commission"], 2),
                "orders": w["orders"],
                "cancelled": w["cancelled"],
            }
            for w in sorted(weeks.values(), key=lambda x: x["week_num"])
        ],
        "monthly": {
            "sales": round(month_sales, 2),
            "for_pay": round(month_for_pay, 2),
            "commission": round(month_commission, 2),
            "orders": month_orders,
            "cancelled": month_cancelled,
            "from_api": True,
        },
        "uploaded": [
            {
                "id": u.id,
                "filename": u.filename,
                "period": f"{u.period_start.strftime('%m-%d')} ~ {u.period_end.strftime('%m-%d')}" if u.period_start else "",
                "sales": round(u.total_sales, 2),
                "for_pay": round(u.total_for_pay, 2),
            }
            for u in uploads
        ],
        "upload_totals": {
            "sales": round(upload_sales, 2),
            "for_pay": round(upload_for_pay, 2),
        },
    }


# ── Excel Upload ───────────────────────────────────────

import os
import uuid
from fastapi import UploadFile, File, HTTPException, Form
from openpyxl import load_workbook

UPLOAD_DIR = "/usr/share/nginx/html/uploads/reports/"

# WB API JSON → Excel column mapping for reportDetailByPeriod
WB_REPORT_FIELD_MAP = {
    "№": lambda r: str(r.get("gi_id", "")),
    "номер поставки": lambda r: str(r.get("gi_box_type_name", "")),
    "предмет": lambda r: r.get("subject", ""),
    "код номенклатуры": lambda r: str(r.get("nm_id", "")),
    "бренд": lambda r: r.get("brand_name", ""),
    "артикул поставщика": lambda r: r.get("sa_name", ""),
    "название": lambda r: r.get("ts_name", ""),
    "размер": lambda r: r.get("ts_name", ""),
    "баркод": lambda r: str(r.get("barcode", "")),
    "тип документа": lambda r: r.get("doc_type_name", ""),
    "обоснование для оплаты": lambda r: r.get("operation_type", ""),
    "дата заказа покупателем": lambda r: (r.get("order_dt") or "")[:10] if r.get("order_dt") else "",
    "дата продажи": lambda r: (r.get("sale_dt") or "")[:10] if r.get("sale_dt") else "",
    "кол-во": lambda r: r.get("quantity", 0),
    "цена розничная": lambda r: r.get("retail_price", 0),
    "вайлдберриз реализовал товар (пр)": lambda r: r.get("retail_amount", 0),
    "к перечислению продавцу за реализованный товар": lambda r: r.get("ppvz_for_pay", 0),
    "услуги по доставке товара покупателю": lambda r: r.get("delivery_rub", 0),
    "количество доставок": lambda r: r.get("delivery_amount", 0),
    "количество возврата": lambda r: r.get("return_amount", 0),
    "вознаграждение с продаж до вычета услуг поверенного, без ндс": lambda r: r.get("ppvz_vw", 0),
    "хранение": lambda r: r.get("storage_fee", 0),
    "штрафы": lambda r: r.get("penalty", 0),
    "удержания": lambda r: r.get("additional_payment", 0),
    "возмещение за выдачу и возврат товаров на пвз": lambda r: r.get("rebill_logistic_cost", 0),
}


@router.post("/reports/fetch-auto")
async def fetch_and_process(
    start_date: str = Form(...),
    end_date: str = Form(...),
    exchange_rate: float = Form(13),
    tax_rate: float = Form(8),
    fee_rate: float = Form(12),
    db: AsyncSession = Depends(get_db),
):
    """Fetch WB report for date range via API, convert to Excel, process into profit table."""
    service = WBService(db, settings.wb_api_token)
    
    try:
        raw_data = await service.client.get_report_detail(start_date, end_date)
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 429:
            raise HTTPException(status_code=429, detail=f"WB API 请求过于频繁（429），请稍等 1-2 分钟后重试")
        raise HTTPException(status_code=502, detail=f"WB API 请求失败: {str(e)}")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"WB API 请求失败: {str(e)}")
    
    if not raw_data:
        raise HTTPException(status_code=404, detail=f"{start_date} ~ {end_date} 期间没有报表数据")
    
    # Build column headers (Russian order matching WB report export)
    from openpyxl import Workbook
    russian_headers = list(WB_REPORT_FIELD_MAP.keys())
    
    wb_in = Workbook()
    ws_in = wb_in.active
    ws_in.title = "Report"
    ws_in.append(russian_headers)
    
    for record in raw_data:
        row = []
        for h in russian_headers:
            try:
                val = WB_REPORT_FIELD_MAP[h](record)
            except Exception:
                val = ""
            row.append(val)
        ws_in.append(row)
    
    # Save the generated Excel file
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    source_fname = f"WB_API_{start_date}_{end_date}.xlsx"
    source_path = os.path.join(UPLOAD_DIR, source_fname)
    wb_in.save(source_path)
    
    # Save as UploadedReport (platform type)
    report = UploadedReport(
        filename=source_fname,
        file_type="platform",
        period_start=datetime.strptime(start_date, "%Y-%m-%d"),
        period_end=datetime.strptime(end_date, "%Y-%m-%d"),
        total_sales=0,
        total_for_pay=0,
        records_count=len(raw_data),
        source="api",
        file_path=source_path,
    )
    db.add(report)
    await db.commit()
    await db.refresh(report)
    
    # Use shared processing function — merge API report with any existing uploaded reports
    purchase_data = await _load_purchase_data(db)

    # Collect all existing platform file paths (not already being deleted)
    existing_result = await db.execute(
        select(UploadedReport)
        .where(UploadedReport.file_type == "platform")
        .where(UploadedReport.file_path.isnot(None))
        .where(UploadedReport.id != report.id)
    )
    existing_reports = existing_result.scalars().all()
    all_paths = []
    all_cleanup_ids = [report.id]
    all_cleanup_paths = [source_path]
    for er in existing_reports:
        if os.path.exists(er.file_path):
            all_paths.append(er.file_path)
            all_cleanup_ids.append(er.id)
            all_cleanup_paths.append(er.file_path)
    all_paths.append(source_path)

    result = await _process_reports(
        all_paths, purchase_data,
        exchange_rate, tax_rate, fee_rate, db,
        cleanup_ids=all_cleanup_ids,
        cleanup_paths=all_cleanup_paths,
    )
    result["stats"]["start_date"] = start_date
    result["stats"]["end_date"] = end_date
    result["stats"]["source_records"] = len(raw_data)
    return result


def _safe_remove(path: str):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


# Excel 解析/构建是 CPU + 内存消耗大户（单个 1MB 报表 load_workbook 约 150MB RSS）。
# 用固定小线程池串起来跑：既不阻塞事件循环，也不会因 12 个文件同时解析把 3.5G 内存打爆。
from concurrent.futures import ThreadPoolExecutor as _TPE
_PARSE_POOL = _TPE(max_workers=2, thread_name_prefix="xl-parse")
_PROCESS_POOL = _TPE(max_workers=1, thread_name_prefix="xl-process")


async def _in_parse_pool(fn, *args):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_PARSE_POOL, fn, *args)


async def _in_process_pool(fn, *args):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_PROCESS_POOL, fn, *args)


def _parse_purchase_file(file_path: str) -> list:
    """同步解析采购文件（在线程池里跑）。"""
    purchase_data = []
    wb = load_workbook(file_path, data_only=True)
    ws = wb.active
    headers = []
    for row in ws.iter_rows(values_only=True):
        if not row or not any(row):
            continue
        if not headers:
            headers = [str(c or "").strip() for c in row]
            continue
        purchase_data.append({headers[i]: str(row[i] or "") if i < len(row) else "" for i in range(len(headers))})
    return purchase_data


def _scan_platform_file(file_path: str) -> dict:
    """同步统计平台报表汇总（在线程池里跑）。

    ⚠️ 不能用 read_only=True：WB 导出的 xlsx 里 <dimension ref="A1:A1"/> 是错的，
    read_only 模式只读得到 1 行（实测 43 行的报表读成 1 行）。
    """
    total_sales = total_for_pay = total_commission = 0.0
    total_logistics = total_storage = 0.0
    row_count = 0
    col_map = {}
    KNOWN_COLUMNS = {
        "вайлдберриз реализовал товар (пр)": "sales",
        "к перечислению продавцу за реализованный товар": "for_pay",
        "вознаграждение с продаж до вычета услуг поверенного, без ндс": "commission",
        "услуги по доставке товара покупателю": "logistics",
        "хранение": "storage",
        "возмещение за выдачу и возврат товаров на пвз": "returns_fee",
        "дата продажи": "sale_date",
        "дата заказа покупателем": "order_date",
        "тип документа": "doc_type",
        "кол-во": "quantity",
        "цена розничная": "retail_price",
    }
    header_found = False
    wb = load_workbook(file_path, data_only=True)
    try:
        ws = wb.active
        for row in ws.iter_rows(values_only=True):
            if not row or not any(row):
                continue
            row_count += 1
            if not header_found:
                for i, cell in enumerate(row):
                    if cell and isinstance(cell, str):
                        key = cell.strip().lower()
                        if key in KNOWN_COLUMNS:
                            col_map[KNOWN_COLUMNS[key]] = i
                            header_found = True
                if header_found:
                    continue
            if not header_found:
                continue
            try:
                if "sales" in col_map:
                    v = row[col_map["sales"]]
                    if isinstance(v, (int, float)):
                        total_sales += float(v)
                if "for_pay" in col_map:
                    v = row[col_map["for_pay"]]
                    if isinstance(v, (int, float)):
                        total_for_pay += float(v)
                if "commission" in col_map:
                    v = row[col_map["commission"]]
                    if isinstance(v, (int, float)):
                        total_commission += float(v)
                if "logistics" in col_map:
                    v = row[col_map["logistics"]]
                    if isinstance(v, (int, float)):
                        total_logistics += float(v)
                if "storage" in col_map:
                    v = row[col_map["storage"]]
                    if isinstance(v, (int, float)):
                        total_storage += float(v)
            except (ValueError, TypeError, IndexError):
                pass
    finally:
        try:
            wb.close()
        except Exception:
            pass
    return {
        "total_sales": total_sales, "total_for_pay": total_for_pay,
        "total_commission": total_commission, "total_logistics": total_logistics,
        "total_storage": total_storage, "row_count": row_count,
    }


async def _drop_same_name(db: AsyncSession, file_type: str, filename: str, keep_path: str = None):
    """同名文件已存在 → 删除旧记录+旧文件，避免重传同一批时报表被合并两遍。

    WB 导出的报表名带唯一「报告编号」(№xxxxx)，同名即同一份报表。
    """
    try:
        res = await db.execute(
            select(UploadedReport)
            .where(UploadedReport.file_type == file_type)
            .where(UploadedReport.filename == filename)
        )
        for old in res.scalars().all():
            if old.file_path and old.file_path != keep_path:
                _safe_remove(old.file_path)
            await db.delete(old)
        await db.commit()
    except Exception:
        try:
            await db.rollback()
        except Exception:
            pass


@router.post("/reports/upload")
async def upload_report(
    file: UploadFile = File(...),
    file_type: str = Form("platform"),  # "platform" or "purchase"
    db: AsyncSession = Depends(get_db),
):
    """Upload a WB report Excel file (platform) or purchase file (cost+head freight).

    并发安全要点（2026-11 修复）：Excel 解析放线程池、同名文件覆盖、失败清理残留文件。
    """
    name = (file.filename or "").strip()
    if not name.lower().endswith((".xlsx", ".xls")):
        raise HTTPException(status_code=400, detail="仅支持 .xlsx / .xls 文件")

    os.makedirs(UPLOAD_DIR, exist_ok=True)
    file_path = os.path.join(UPLOAD_DIR, f"{uuid.uuid4()}_{name}")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="上传内容为空，请重试")
    with open(file_path, "wb") as f:
        f.write(content)

    try:
        # For purchase files, just save path, minimal parsing
        if file_type == "purchase":
            # Parse purchase file to extract product cost data
            purchase_data = await _in_parse_pool(_parse_purchase_file, file_path)
            await _drop_same_name(db, "purchase", name, file_path)

            report = UploadedReport(
                filename=name,
                file_type="purchase",
                period_start=datetime.utcnow(),
                period_end=datetime.utcnow(),
                total_sales=0,
                total_for_pay=0,
                records_count=len(purchase_data),
                source="upload",
                file_path=file_path,
            )
            db.add(report)
            await db.commit()
            await db.refresh(report)

            return {
                "status": "success",
                "id": report.id,
                "filename": name,
                "file_type": "purchase",
                "rows": len(purchase_data),
            }

        # Platform file parsing (线程池，避免阻塞事件循环拖垮并发上传)
        stats = await _in_parse_pool(_scan_platform_file, file_path)
        total_sales = stats["total_sales"]
        total_for_pay = stats["total_for_pay"]
        total_commission = stats["total_commission"]
        total_logistics = stats["total_logistics"]
        total_storage = stats["total_storage"]
        row_count = stats["row_count"]

        await _drop_same_name(db, "platform", name, file_path)

        report = UploadedReport(
            filename=name,
            file_type="platform",
            period_start=datetime.utcnow(),
            period_end=datetime.utcnow(),
            total_sales=total_sales,
            total_for_pay=total_for_pay,
            total_commission=total_commission,
            total_logistics=total_logistics,
            total_storage=total_storage,
            records_count=row_count,
            source="upload",
            file_path=file_path,
        )
        db.add(report)
        await db.commit()
        await db.refresh(report)

        return {
            "status": "success",
            "id": report.id,
            "filename": name,
            "file_type": "platform",
            "total_sales": round(total_sales, 2),
            "total_for_pay": round(total_for_pay, 2),
            "rows": row_count,
        }

    except HTTPException:
        _safe_remove(file_path)
        raise
    except Exception as e:
        _safe_remove(file_path)   # 失败别在 uploads 目录留孤儿文件
        msg = str(e)
        if "database is locked" in msg.lower():
            detail = "服务器繁忙（数据库写入排队超时），请重试该文件"
        else:
            detail = f"解析失败：{msg}"
        raise HTTPException(status_code=400, detail=detail)


@router.post("/reports/uploaded/{report_id}/delete")
async def delete_uploaded_report(
    report_id: int,
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(UploadedReport).where(UploadedReport.id == report_id))
    report = result.scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail="报表不存在")
    await db.delete(report)
    await db.commit()
    return {"status": "success", "id": report_id}


@router.get("/reports/uploaded")
async def list_uploaded_reports(
    limit: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(UploadedReport).order_by(desc(UploadedReport.uploaded_at)).limit(limit)
    )
    reports = result.scalars().all()
    
    return {
        "items": [
            {
                "id": r.id,
                "filename": r.filename,
                "period_start": r.period_start.strftime("%Y-%m-%d") if r.period_start else "",
                "period_end": r.period_end.strftime("%Y-%m-%d") if r.period_end else "",
                "total_sales": round(r.total_sales, 2),
                "total_for_pay": round(r.total_for_pay, 2),
                "total_commission": round(r.total_commission, 2),
                "total_logistics": round(r.total_logistics, 2),
                "total_storage": round(r.total_storage, 2),
                "records_count": r.records_count,
                "source": r.source,
                "uploaded_at": r.uploaded_at.strftime("%m-%d %H:%M") if r.uploaded_at else "",
            }
            for r in reports
        ]
    }


# ── Product Analysis from Uploaded Excel ──────────────────

import glob as glob_module
import os as os_module

@router.get("/reports/products")
async def get_product_analysis(
    db: AsyncSession = Depends(get_db),
):
    """Parse the latest uploaded Excel file and return product-level aggregation."""
    upload_dir = UPLOAD_DIR
    files = glob_module.glob(os_module.path.join(upload_dir, "*.xlsx"))
    if not files:
        raise HTTPException(status_code=404, detail="没有找到已上传的 Excel 文件")
    
    latest = max(files, key=os_module.path.getmtime)
    
    try:
        wb = load_workbook(latest, data_only=True)
        ws = wb.active
        
        col_map = {}
        KNOWN = {
            "артикул поставщика": "article",
            "название": "name",
            "предмет": "category",
            "размер": "size",
            "бренд": "brand",
            "вайлдберриз реализовал товар (пр)": "sales",
            "к перечислению продавцу за реализованный товар": "for_pay",
            "кол-во": "qty",
            "цена розничная": "retail_price",
            "вознаграждение с продаж до вычета услуг поверенного, без ндс": "commission",
            "услуги по доставке товара покупателю": "logistics",
        }
        
        header_found = False
        products = {}
        total_sales = 0.0
        total_for_pay = 0.0
        
        for row in ws.iter_rows(values_only=True):
            if not row or not any(row):
                continue
            
            if not header_found:
                for i, cell in enumerate(row):
                    if cell and isinstance(cell, str):
                        key = cell.strip().lower()
                        if key in KNOWN:
                            col_map[KNOWN[key]] = i
                            header_found = True
                if header_found:
                    continue
                continue
            
            try:
                article = str(row[col_map.get("article", -1)] or "").strip() if "article" in col_map else ""
                name = str(row[col_map.get("name", -1)] or "").strip() if "name" in col_map else ""
                category = str(row[col_map.get("category", -1)] or "").strip() if "category" in col_map else ""
                
                if not article:
                    continue
                
                sales = float(row[col_map["sales"]]) if "sales" in col_map and isinstance(row[col_map["sales"]], (int, float)) else 0
                for_pay = float(row[col_map["for_pay"]]) if "for_pay" in col_map and isinstance(row[col_map["for_pay"]], (int, float)) else 0
                qty = float(row[col_map.get("qty", -1)] or 0) if "qty" in col_map and isinstance(row[col_map.get("qty", -1)], (int, float)) else 0
                
                if article not in products:
                    products[article] = {
                        "article": article,
                        "name": name or article,
                        "category": category,
                        "sales": 0.0,
                        "for_pay": 0.0,
                        "qty": 0,
                        "variants": 0,
                        "sizes": set(),
                    }
                
                p = products[article]
                p["sales"] += sales
                p["for_pay"] += for_pay
                p["qty"] += qty
                total_sales += sales
                total_for_pay += for_pay
                
                if "size" in col_map:
                    sz = str(row[col_map["size"]] or "").strip()
                    if sz:
                        p["sizes"].add(sz)
                
            except (ValueError, TypeError, IndexError):
                pass
        
        result = []
        for article, p in products.items():
            p["variants"] = len(p["sizes"])
            del p["sizes"]
            result.append(p)
        
        result.sort(key=lambda x: x["sales"], reverse=True)
        
        return {
            "products": result,
            "total_products": len(result),
            "total_sales": round(total_sales, 2),
            "total_for_pay": round(total_for_pay, 2),
        }
    
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"解析失败: {str(e)}")


# ── Multi-sheet Processing & Download ────────────────────
# Translates raw WB report → 初处理 → 销售/物流/仓储/广告 → 利润表

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
import re

# Russian → Chinese header mapping
HEADER_MAP = {
    "№": "报告编号",
    "номер поставки": "供货编号",
    "предмет": "商品品类",
    "код номенклатуры": "WB商品编号",
    "бренд": "品牌",
    "артикул поставщика": "卖家商品编号",
    "название": "商品名称",
    "размер": "尺寸",
    "баркод": "条形码",
    "тип документа": "文档类型",
    "обоснование для оплаты": "付款依据",
    "дата заказа покупателем": "买家下单日期",
    "дата продажи": "销售日期",
    "кол-во": "数量",
    "цена розничная": "零售价",
    "вайлдберриз реализовал товар (пр)": "WB销售商品",
    "согласованный продуктовый дисконт, %": "协商商品折扣，%",
    "промокод, %": "促销码，%",
    "итоговая согласованная скидка, %": "最终协商折扣，%",
    "цена розничная с учетом согласованной скидки": "零售价格（包含最终折扣）",
    "размер снижения квв из-за рейтинга, %": "由于卖家评级而减少的WB佣金比例，%",
    "размер изменения квв из-за акции, %": "由于促销活动而减少WB佣金比例，%",
    "платформенные скидки, %": "平台折扣（ %）",
    "размер квв, %": "WB佣金比例，%",
    "размер квв без ндс, % базовый": "WB基础佣金比例（不含增值税），%",
    "итоговый квв без ндс, %": "WB最终佣金比例（不含增值税），%",
    "вознаграждение с продаж до вычета услуг поверенного, без ндс": "未扣除代理服务费和增值税的销售佣金",
    "возмещение за выдачу и возврат товаров на пвз": "取件和退货服务费用赔偿",
    "компенсация платёжных услуг/комиссия за интеграцию платёжных сервисов": "支付服务补偿/支付服务集成佣金",
    "размер компенсации платёжных услуг/комиссии за интеграцию платёжных сервисов, %": "支付服务补偿金额/支付服务集成佣金",
    "тип платежа: компенсация платёжных услуг/комиссия за интеграцию платёжных сервисов": "支付类型：支付服务补偿/支付服务集成佣金",
    "вознаграждение вайлдберриз (вв), без ндс": "WB佣金（不含增值税）",
    "ндс с вознаграждения вайлдберриз": "WB佣金增值税",
    "к перечислению продавцу за реализованный товар": "支付给卖家的已售商品金额",
    "количество доставок": "交付数量",
    "количество возврата": "退货数量",
    "услуги по доставке товара покупателю": "向买家交付货物的服务",
    "дата начала действия фиксации": "承诺开始日期",
    "дата конца действия фиксации": "固定折扣截止日期",
    "признак услуги платной доставки": "付费送货服务的标志",
    "общая сумма штрафов": "罚款总额",
    "корректировка вознаграждения вайлдберриз (вв)": "WB佣金调整",
    "виды логистики, штрафов и корректировок вв": "WB的物流、罚款和调整类型",
    "виды доставок, штрафов и корректировок вв": "WB的物流、罚款和调整类型",
    "стикер мп": "FBS标签",
    "наименование банка-эквайера": "收单银行名称",
    "номер офиса": "办公室号码",
    "наименование офиса доставки": "送货点名称",
    "инн партнера": "合作站点税号",
    "партнер": "合作站点",
    "склад": "仓库",
    "страна": "国家",
    "тип коробов": "包装盒类型",
    "номер таможенной декларации": "报关单号",
    "номер сборочного задания": "装配任务编号",
    "код маркировки": "标记编码",
    "шк": "仓库标签",
    "srid": "Srid",
    "возмещение издержек по перевозке/по складским операциям с товаром": "运输/仓储运营费用",
    "организатор перевозки": "承运人",
    "хранение": "仓储费",
    "удержания": "扣款",
    "операции на приемке": "验收操作",
    "услуга по обработке товара": "验收操作",  # 2026-10 新版报表把入库验收费用列从"операции на приемке"改名为此
    "фиксированный коэффициент склада по поставке": "固定仓库供应比例",
    "признак продажи юридическому лицу": "售卖给法人实体",
    "номер короба для обработки товара": "用于处理商品的箱号",
    "скидка по программе софинансирования": "联合融资计划折扣",
    "скидка wibes, %": "Wibes折扣比例%",
    "компенсация скидки по программе лояльности": "忠诚度计划折扣补偿",
    "стоимость участия в программе лояльности": "忠诚度计划参与费用",
    "сумма баллов, удержанных по программе лояльности": "忠诚度计划扣除的积分总额",
    "id корзины заказа": "订单购物车ID",
    "разовое изменение срока перечисления денежных средств": "一次性结算周期变更",
    "id собственной акции продавца с дополнительной скидкой": "卖家自定义额外折扣活动的ID",
    "размер дополнительной скидки по собственной акции продавца, %": "卖家自定义额外折扣活动的折扣幅度（%）",
    "способы продажи и тип товара": "销售方式与商品类型",
    "уникальный идентификатор скидки лояльности от продавца": "卖家忠诚度折扣的唯一标识符",
    "размер скидки лояльности от продавца, %": "卖家忠诚度折扣比例（%）",
    "id промокода": "优惠码ID",
    "скидка за промокод, %": "优惠码折扣 (%)",
    "id подменного артикула": "替换商品编号Id",
    "скидка по подменному артикулу, %": "替换商品编号折扣 (%)",
    "оптовая скидка для бизнеса, %": "企业批发折扣（%）",
    "инн покупателя-юрлица или ип": "法人实体或个体工商户买家的纳税人识别号",
    "оплата социальным сертификатом": "社会支付凭证",
    "коэффициент логистики": "物流系数",
    "коэффициент доставки": "物流系数",
}
# WB 报表部分俄文用 NFD(и+组合符 U+0306) 而非 NFC(预组合 й U+0439)，查表前统一规范化为 NFC
HEADER_MAP = {unicodedata.normalize("NFC", k): v for k, v in HEADER_MAP.items()}

# Payment type translation
PAYMENT_TYPE_MAP = {
    "продажа": "销售",
    "логистика": "物流费",
    "удержание": "平台扣款",
    "хранение": "仓储费",
    "штраф": "罚款",
    "возврат": "退货 / 退款",
    "доставка": "配送费",
    "обработка товара": "商品处理",
    "услуга по обработке товара": "商品处理服务",
    "услуга по подготовке короба к складской обработке": "用于准备集装箱进行仓储处理的服务",
    "коррекция продаж": "销售调整",
    "коррекция хранения": "仓储校正",
    "коррекция стоимости доставки": "配送成本调整",
    "сумма баллов, удержанных в рамках акции \"баллы за отзывы\"": "\"评价有礼\" 活动扣除的积分金额",
    "стоимость участия в программе лояльности": "忠诚度计划参与费用（会员 / 订阅折扣成本）",
    "коррекция компенсации скидки по программе лояльности": "忠诚度计划折扣补偿费的调整",
    "компенсация скидки по программе лояльности": "忠诚度计划折扣补偿（费）",
    "возмещение издержек по перемещению и операционной обработке товара": "商品移动（调拨）与运营处理费用的补偿",
    "возмещение издержек по перевозке/по складским операциям с товаром": "运输费用 / 仓储操作费用的补偿",
    "возмещение за выдачу и возврат товаров на пвз": "自提点商品发放与退货的费用补偿",
}
# 同上：付款依据查表前统一 NFC
PAYMENT_TYPE_MAP = {unicodedata.normalize("NFC", k): v for k, v in PAYMENT_TYPE_MAP.items()}

# 付款依据 → 分类归属：翻译后的中文值 → 分类类别。
# 与 PAYMENT_TYPE_MAP 解耦：翻译显示文字可自由调整，分类表名(销售/物流/仓储/广告/罚款/退货/入库验收)
# 与利润聚合逻辑保持稳定，不受翻译文案变化影响。未列入此表的值仅翻译、不进入任何分类表。
PAYMENT_CATEGORY_MAP = {
    "销售": "销售",
    "销售调整": "销售调整",
    "物流费": "物流",
    "配送费": "物流",
    "仓储费": "仓储",
    "平台扣款": "广告",
    "罚款": "罚款",
    "退货 / 退款": "退货",
    "商品处理": "入库验收",
    "商品处理服务": "入库验收",
    "配送成本调整": "配送成本调整",
    "\"评价有礼\" 活动扣除的积分金额": "杂费",
    "忠诚度计划折扣补偿费的调整": "杂费",
    "忠诚度计划参与费用（会员 / 订阅折扣成本）": "杂费",
    "用于准备集装箱进行仓储处理的服务": "杂费",
}

CATEGORY_COLUMNS = {
    "销售": ["条形码", "尺寸", "付款依据", "销售日期", "数量", "支付给卖家的已售商品金额", "仓库"],
    "销售调整": ["条形码", "尺寸", "付款依据", "销售日期", "数量", "支付给卖家的已售商品金额"],
    "物流": ["条形码", "尺寸", "付款依据", "销售日期", "交付数量", "退货数量", "向买家交付货物的服务", "销售方式与商品类型", "WB的物流、罚款和调整类型"],
    "配送成本调整": ["条形码", "尺寸", "付款依据", "销售日期", "向买家交付货物的服务"],
    "仓储": ["付款依据", "销售日期", "仓储费"],
    "广告": ["付款依据", "销售日期", "WB的物流、罚款和调整类型", "扣款"],
    "罚款": ["付款依据", "销售日期", "罚款总额", "WB的物流、罚款和调整类型"],
    "退货": ["条形码", "付款依据", "销售日期", "数量", "支付给卖家的已售商品金额", "退货数量"],
    "入库验收": ["条形码", "尺寸", "付款依据", "销售日期", "验收操作"],
    "杂费": ["条形码", "尺寸", "付款依据", "忠诚度计划参与费用", "忠诚度计划扣除的积分总额", "验收操作"],
}


def extract_product_code(barcode):
    if not barcode:
        return None
    b = str(barcode).strip().upper()
    m = re.match(r'^([A-Z]+)', b)
    if m:
        return m.group(1)
    return b[:4]


def style_header(ws, row=1):
    hf = Font(name='Calibri', bold=True, color="FFFFFF", size=11)
    hfill = PatternFill("solid", fgColor="4472C4")
    thin = Side(style='thin', color='D9D9D9')
    border = Border(bottom=thin)
    for cell in ws[row]:
        cell.font = hf
        cell.fill = hfill
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.border = border


def auto_width(ws):
    for col in ws.columns:
        max_len = 0
        cl = col[0].column_letter
        for cell in col:
            val = str(cell.value or "")
            max_len = max(max_len, len(val.encode('utf-8')))
        ws.column_dimensions[cl].width = min(max_len * 0.8 + 2, 35)


# ── Shared processing functions ─────────────────────────

async def _load_purchase_data(db: AsyncSession) -> dict:
    """Load purchase data from the latest purchase file in DB.

    注意：历史采购文件的源文件可能在处理后被清理，所以按时间倒序多看几条，
    跳过文件已不存在的记录（否则会静默返回空字典 → 货本/头程全 0）。
    """
    purchase_data = {}
    purchase_result = await db.execute(
        select(UploadedReport)
        .where(UploadedReport.file_type == "purchase")
        .where(UploadedReport.file_path.isnot(None))
        .order_by(desc(UploadedReport.uploaded_at))
        .limit(10)
    )
    purchase_report = None
    for cand in purchase_result.scalars().all():
        if cand.file_path and os.path.exists(cand.file_path):
            purchase_report = cand
            break
    if purchase_report:
        try:
            wb_p = load_workbook(purchase_report.file_path, data_only=True)
            ws_p = wb_p.active
            p_headers = []
            name_col = cost_col = head_col = label_col = -1
            for row in ws_p.iter_rows(values_only=True):
                if not row or not any(row):
                    continue
                if not p_headers:
                    p_headers = [str(c or "").strip() for c in row]
                    for i, h in enumerate(p_headers):
                        hl = h.lower()
                        if hl == "品名":
                            name_col = i
                        elif any(kw in hl for kw in ("单套货本", "货本", "成本", "себестоимость")):
                            cost_col = i
                        elif any(kw in hl for kw in ("单套头程", "头程", "运费", "первая миля")):
                            head_col = i
                        elif any(kw in hl for kw in ("单套标签", "标签", "наклейка")):
                            label_col = i
                    continue
                if name_col < 0:
                    continue
                name_val = str(row[name_col] or "").strip() if name_col < len(row) else ""
                if not name_val:
                    continue
                cost_val = float(row[cost_col]) if cost_col >= 0 and cost_col < len(row) and isinstance(row[cost_col], (int, float)) else 0.0
                head_val = float(row[head_col]) if head_col >= 0 and head_col < len(row) and isinstance(row[head_col], (int, float)) else 0.0
                label_val = float(row[label_col]) if label_col >= 0 and label_col < len(row) and isinstance(row[label_col], (int, float)) else 0.0
                purchase_data[name_val] = {"cost": cost_val, "head_freight": head_val, "label_cost": label_val}
        except Exception:
            pass
    return purchase_data


def _process_reports_core(
    file_paths: list,
    purchase_data: dict,
    exchange_rate: float,
    tax_rate: float,
    fee_rate: float,
) -> dict:
    """纯同步的 Excel 构建核心（由 _process_reports 用线程池调用）。

    Process one or more WB report Excel files into multi-sheet output.
    Multiple files are merged (same product aggregated).
    """
    try:
        # Read all files and merge rows
        all_raw_rows = []
        master_headers = None
        for fp in file_paths:
            wb_in = load_workbook(fp, data_only=True)
            raw_sheet = wb_in[wb_in.sheetnames[0]]
            rows = list(raw_sheet.iter_rows(values_only=True))
            if not rows:
                continue
            if master_headers is None:
                master_headers = [str(c or "").strip().lower() for c in rows[0]]
                all_raw_rows.append(rows[0])  # header row once
            # skip header for subsequent files
            all_raw_rows.extend(rows[1:])

        rows_raw = all_raw_rows
        if not rows_raw or master_headers is None:
            raise HTTPException(status_code=400, detail="所有工作表为空或文件格式不一致")

        raw_headers = master_headers
        cn_headers = [HEADER_MAP.get(unicodedata.normalize("NFC", h), h) for h in raw_headers]
        col_idx = {h: i for i, h in enumerate(cn_headers)}

        wb_out = Workbook()
        wb_out._named_styles['Normal'].font = Font(name='Calibri', size=11)

        payment_col = col_idx.get("付款依据", -1)
        barcode_col = col_idx.get("条形码", -1)
        product_name_col = col_idx.get("商品名称", -1)
        qty_col = col_idx.get("数量", -1)
        for_pay_col = col_idx.get("支付给卖家的已售商品金额", -1)
        retail_col = col_idx.get("零售价", -1)
        delivery_qty_col = col_idx.get("交付数量", -1)
        return_qty_col = col_idx.get("退货数量", -1)
        logistics_col = col_idx.get("向买家交付货物的服务", -1)
        storage_col = col_idx.get("仓储费", -1)
        deduct_col = col_idx.get("扣款", -1)
        penalty_col = col_idx.get("罚款总额", -1)
        adj_type_col = col_idx.get("WB的物流、罚款和调整类型", -1)
        acceptance_col = col_idx.get("验收操作", -1)

        def get_val(row, idx):
            if idx >= 0 and idx < len(row):
                return row[idx]
            return None

        processed_rows = []
        for row in rows_raw[1:]:
            if not row or not any(row):
                continue
            new_row = list(row)
            if payment_col >= 0 and payment_col < len(new_row):
                orig = unicodedata.normalize("NFC", str(new_row[payment_col] or "").strip().lower())
                translated = PAYMENT_TYPE_MAP.get(orig, new_row[payment_col])
                new_row[payment_col] = translated
            processed_rows.append(new_row)

        # 注意：不对行级 gi_id 去重，因为 WB 网页导出的 Excel 中"报告编号"(№)是文件内行号，非全局唯一ID。
        # 不同文件的行号会重叠，导致数据被误删。产品级聚合（按条码前缀）已能正确处理同品合并。

        # 原始表 = 用户上传的原始数据(俄文表头, 不做任何翻译/改动), 放在最前
        ws_raw = wb_out.active
        ws_raw.title = "原始表"
        for raw_row in all_raw_rows:
            ws_raw.append(list(raw_row))

        ws_proc = wb_out.create_sheet("初处理")
        ws_proc.append(cn_headers)
        for row in processed_rows:
            ws_proc.append(row)
        style_header(ws_proc)
        auto_width(ws_proc)

        # Category sheets
        categorized = {"销售": [], "销售调整": [], "物流": [], "配送成本调整": [], "入库验收": [], "仓储": [], "广告": [], "罚款": [], "退货": [], "杂费": []}
        for row in processed_rows:
            pv = str(get_val(row, payment_col) or "").strip()
            cat = PAYMENT_CATEGORY_MAP.get(pv)
            if cat:
                categorized[cat].append(row)

        CATS = {
            "销售": ["条形码", "尺寸", "付款依据", "销售日期", "数量", "支付给卖家的已售商品金额", "仓库"],
            "销售调整": ["条形码", "尺寸", "付款依据", "销售日期", "数量", "支付给卖家的已售商品金额"],
            "物流": ["条形码", "尺寸", "付款依据", "销售日期", "交付数量", "退货数量", "向买家交付货物的服务", "销售方式与商品类型", "WB的物流、罚款和调整类型"],
            "配送成本调整": ["条形码", "尺寸", "付款依据", "销售日期", "向买家交付货物的服务"],
            "入库验收": ["条形码", "尺寸", "付款依据", "销售日期", "验收操作"],
            "仓储": ["付款依据", "销售日期", "仓储费"],
            "广告": ["付款依据", "销售日期", "WB的物流、罚款和调整类型", "扣款"],
            "罚款": ["付款依据", "销售日期", "罚款总额", "WB的物流、罚款和调整类型"],
            "退货": ["条形码", "付款依据", "销售日期", "数量", "支付给卖家的已售商品金额", "退货数量"],
            "杂费": ["条形码", "尺寸", "付款依据", "忠诚度计划参与费用", "忠诚度计划扣除的积分总额", "验收操作"],
        }

        for cat_name, cat_rows in categorized.items():
            if not cat_rows:
                continue
            ws = wb_out.create_sheet(cat_name)
            cols_needed = CATS[cat_name]
            ws.append(cols_needed)
            for row in cat_rows:
                new_row = [get_val(row, col_idx.get(c, -1)) for c in cols_needed]
                ws.append(new_row)
            style_header(ws)
            auto_width(ws)

        # Profit table
        products = {}
        for row in processed_rows:
            pv = str(get_val(row, payment_col) or "").strip()
            cat = PAYMENT_CATEGORY_MAP.get(pv)
            barcode = str(get_val(row, barcode_col) or "")
            code = extract_product_code(barcode)
            product_name = str(get_val(row, product_name_col) or "").strip() if product_name_col >= 0 else ""
            if not code:
                continue
            if code not in products:
                products[code] = {"code": code, "name": product_name, "barcode": barcode, "qty": 0, "for_pay": 0.0,
                                  "logistics": 0.0, "delivery_adj": 0.0, "delivery_qty": 0, "return_qty": 0, "return_amount": 0.0,
                                  "acceptance_fee": 0.0, "sales_adj": 0.0}
            p = products[code]
            if product_name and not p["name"]:
                p["name"] = product_name
            if cat == "销售":
                qty = float(get_val(row, qty_col) or 0)
                fp = float(get_val(row, for_pay_col) or 0)
                p["qty"] += qty
                p["for_pay"] += fp
            elif cat == "销售调整":
                p["sales_adj"] += float(get_val(row, for_pay_col) or 0)
            elif cat == "物流":
                lc = float(get_val(row, logistics_col) or 0)
                p["logistics"] += lc
                rq = float(get_val(row, return_qty_col) or 0)
                p["return_qty"] += rq
            elif cat == "配送成本调整":
                # 配送成本调整(Коррекция стоимости доставки) 取自「向买家交付货物的服务」
                p["delivery_adj"] += float(get_val(row, logistics_col) or 0)
            elif cat == "退货":
                ret_amt = float(get_val(row, for_pay_col) or 0)
                p["return_amount"] += ret_amt
            elif cat == "入库验收":
                acc = float(get_val(row, acceptance_col) or 0)
                p["acceptance_fee"] += acc

        total_storage = sum(
            float(get_val(row, storage_col) or 0)
            for row in processed_rows
            if PAYMENT_CATEGORY_MAP.get(str(get_val(row, payment_col) or "").strip()) == "仓储"
        )
        total_qty = sum(p["qty"] for p in products.values()) or 1
        storage_per_unit = total_storage / total_qty

        # 2026-12 新扣税/手续费逻辑(见下 after_tax)：税基=支付金额(for_pay)，回款手续费基=税后金额

        profit_data = []
        for code in sorted(products, key=lambda c: products[c]["for_pay"], reverse=True):
            p = products[code]
            qty = p["qty"]
            for_pay = p["for_pay"]
            logistics = p["logistics"]

            avg_price = round(for_pay / qty, 2) if qty > 0 else 0
            avg_log = round(logistics / qty, 2) if qty > 0 else 0
            storage_fee = round(qty * storage_per_unit, 2)

            purch = purchase_data.get(code, None) or purchase_data.get(p["name"], None) or {"cost": 0, "head_freight": 0, "label_cost": 0}
            cost_per_unit = purch["cost"]
            head_per_unit = purch["head_freight"]
            label_cost_rub = purch.get("label_cost", 0)  # 卢布
            cost_total = round(cost_per_unit * qty, 2)
            head_total = round(head_per_unit * qty, 2)
            label_total_rub = round(label_cost_rub * qty, 2)

            total_sum = round(for_pay + p["sales_adj"] - p["return_amount"] - logistics - p["delivery_adj"] - p["acceptance_fee"] - storage_fee - label_total_rub, 2)
            after_tax = round((total_sum - for_pay * tax_rate / 100) * (1 - fee_rate / 100), 2)
            to_cny = round(after_tax / exchange_rate, 2)

            return_qty = int(p["return_qty"])
            conversion_rate = round(qty / (qty + return_qty) * 100, 1) if (qty + return_qty) > 0 else 100.0

            total_profit = round(to_cny - cost_total - head_total, 2)
            # 单套仓储费 = 仓储费 / 数量
            storage_per_unit_val = round(storage_per_unit, 2)

            profit_data.append([code, int(qty), avg_price, round(for_pay, 2),
                                round(p["sales_adj"], 2),
                                round(p["return_amount"], 2), return_qty, conversion_rate,
                                avg_log, round(logistics, 2),
                                round(p["delivery_adj"], 2),
                                round(p["acceptance_fee"], 2),
                                storage_per_unit_val, storage_fee,
                                label_cost_rub, label_total_rub,
                                total_sum, after_tax, to_cny,
                                cost_per_unit, head_per_unit,
                                cost_total, head_total,
                                total_profit,
                                round(total_profit / qty, 2) if qty > 0 else 0])

        ws_profit = wb_out.create_sheet("利润总表")
        profit_h = ["品名", "数量", "平均单套售价", "支付金额", "销售调整",
                    "退货金额", "拒收数量", "成交率%", "平均单套物流", "物流费",
                    "配送成本调整",
                    "入库验收费用",
                    "单套仓储费", "仓储费",
                    "单套标签(₽)", "标签总计(₽)",
                    "总和", "扣税和手续费后", "汇率转人民币",
                    "单套货本", "单套头程",
                    "货本总计", "头程总计",
                    "总利润", "单个利润"]
        ws_profit.append(profit_h)
        red_fill = PatternFill("solid", fgColor="FF4444")
        red_font = Font(color="FFFFFF", bold=True)
        # 公式里参数用整洁写法(整数不带.0)
        er_s = int(exchange_rate) if float(exchange_rate).is_integer() else exchange_rate
        tr_s = int(tax_rate) if float(tax_rate).is_integer() else tax_rate
        fr_s = int(fee_rate) if float(fee_rate).is_integer() else fee_rate
        for row_data in profit_data:
            ws_profit.append(row_data)
            # 成交率% 现在在第8列(插入"销售调整"后)，<70% 标红
            row_num = ws_profit.max_row
            conversion_cell = ws_profit.cell(row=row_num, column=8)
            if isinstance(conversion_cell.value, (int, float)) and conversion_cell.value < 70:
                conversion_cell.fill = red_fill
                conversion_cell.font = red_font
            # 派生列改 Excel 公式(用户改上面数据行时自动重算)：
            # 总和(Q17) / 扣税和手续费后(R18) / 汇率转人民币(S19) / 货本总计(V22) / 头程总计(W23) / 总利润(X24) / 单个利润(Y25)
            r = row_num
            ws_profit.cell(row=r, column=17, value=f"=ROUND(D{r}+E{r}-F{r}-J{r}-K{r}-L{r}-N{r}-P{r},2)")
            ws_profit.cell(row=r, column=18, value=f"=ROUND((Q{r}-D{r}*{tr_s}/100)*(1-{fr_s}/100),2)")
            ws_profit.cell(row=r, column=19, value=f"=ROUND(R{r}/{er_s},2)")
            ws_profit.cell(row=r, column=22, value=f"=ROUND(T{r}*B{r},2)")
            ws_profit.cell(row=r, column=23, value=f"=ROUND(U{r}*B{r},2)")
            ws_profit.cell(row=r, column=24, value=f"=ROUND(S{r}-V{r}-W{r},2)")
            ws_profit.cell(row=r, column=25, value=f"=IF(B{r}=0,0,ROUND(X{r}/B{r},2))")
        # 求和行(标黄): D(4)支付金额 E(5)销售调整 J(10)物流费 K(11)配送成本调整 L(12)入库验收费用 N(14)仓储费 P(16)标签总计 Q(17)总和 V(22)货本总计 W(23)头程总计
        # 用 Excel 公式(=SUM(列2:列N))代替固定数值，用户改上面数据行时求和自动更新
        sum_cols = [4, 5, 10, 11, 12, 14, 16, 17, 22, 23]
        sum_row = ws_profit.max_row + 1
        ws_profit.cell(row=sum_row, column=1, value="求和")
        yellow_fill = PatternFill("solid", fgColor="FFFF00")
        sum_font = Font(bold=True)
        for c in sum_cols:
            letter = get_column_letter(c)
            cell = ws_profit.cell(row=sum_row, column=c, value=f"=SUM({letter}2:{letter}{sum_row - 1})")
            cell.fill = yellow_fill
            cell.font = sum_font
        style_header(ws_profit)
        auto_width(ws_profit)

        fname = f"WB_processed_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        out_path = os.path.join(UPLOAD_DIR, fname)
        wb_out.save(out_path)

        return {
            "filename": fname,
            "stats": {
                "total_rows": len(processed_rows),
                "sales_rows": len(categorized.get("销售", [])),
                "logistics_rows": len(categorized.get("物流", [])),
                "storage_rows": len(categorized.get("仓储", [])),
                "ad_rows": len(categorized.get("广告", [])),
                "penalty_rows": len(categorized.get("罚款", [])),
                "return_rows": len(categorized.get("退货", [])),
                "products": len(profit_data),
                "total_storage": round(total_storage, 2),
                "exchange_rate": exchange_rate,
                "tax_rate": tax_rate,
                "fee_rate": fee_rate,
            }
        }

    except HTTPException:
        raise
    except Exception as e:
        import traceback
        raise HTTPException(status_code=400, detail=f"处理失败: {str(e)}\n{traceback.format_exc()}")


async def _process_reports(
    file_paths: list,
    purchase_data: dict,
    exchange_rate: float,
    tax_rate: float,
    fee_rate: float,
    db: AsyncSession,
    cleanup_ids: list = None,
    cleanup_paths: list = None,
) -> dict:
    """异步包装：Excel 构建是 CPU 密集的同步代码，放线程池跑，
    否则会阻塞 uvicorn 事件循环 —— 处理期间整个系统（含上传）全部卡死。"""
    core = await _in_process_pool(
        _process_reports_core, file_paths, purchase_data, exchange_rate, tax_rate, fee_rate
    )
    fname = core["filename"]

    # Cleanup source files
    if cleanup_paths:
        for p in cleanup_paths:
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass
    if cleanup_ids:
        for rid in cleanup_ids:
            try:
                r = await db.execute(select(UploadedReport).where(UploadedReport.id == rid))
                rec = r.scalar_one_or_none()
                if rec:
                    await db.delete(rec)
            except Exception:
                pass
    # Remove old *processed* files only —— 别删用户的采购文件/待处理报表
    for old_f in os.listdir(UPLOAD_DIR):
        if old_f != fname and old_f.startswith("WB_processed_") and old_f.endswith(".xlsx"):
            try:
                os.remove(os.path.join(UPLOAD_DIR, old_f))
            except Exception:
                pass
    await db.commit()

    return {
        "status": "success",
        "filename": fname,
        "download_url": f"/api/v1/reports/process/download/{fname}",
        "stats": core["stats"],
    }


@router.post("/reports/process")
async def process_reports(
    exchange_rate: float = 13,
    tax_rate: float = 8,
    fee_rate: float = 12,
    db: AsyncSession = Depends(get_db),
):
    """Process ALL uploaded platform reports → one merged multi-sheet Excel download.
    Uses latest purchase file for cost/head_freight if available.
    Same product across multiple files is aggregated; duplicate orders (by gi_id) are deduplicated.
    Accepts: exchange_rate, tax_rate(%), fee_rate(%).
    """
    # Find all platform reports
    result = await db.execute(
        select(UploadedReport)
        .where(UploadedReport.file_type == "platform")
        .where(UploadedReport.file_path.isnot(None))
        .order_by(desc(UploadedReport.uploaded_at))
    )
    reports = result.scalars().all()
    if not reports:
        raise HTTPException(status_code=404, detail="没有找到已上传的平台报表")

    file_paths = []
    cleanup_ids = []
    cleanup_paths = []
    for r in reports:
        if os.path.exists(r.file_path):
            file_paths.append(r.file_path)
            cleanup_ids.append(r.id)
            cleanup_paths.append(r.file_path)

    if not file_paths:
        raise HTTPException(status_code=404, detail="已上传的平台报表文件都不存在")

    purchase_data = await _load_purchase_data(db)
    return await _process_reports(file_paths, purchase_data, exchange_rate, tax_rate, fee_rate, db, cleanup_ids=cleanup_ids, cleanup_paths=cleanup_paths)


@router.get("/reports/process/download/{filename}")
async def download_processed_file(filename: str):
    """Download a processed report file."""
    file_path = os.path.join(UPLOAD_DIR, filename)
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="文件不存在或已过期")
    return FileResponse(
        file_path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=filename
    )


# ── Inventory (库存统计) ──────────────────────────────

class InventoryAddRequest(BaseModel):
    product_name: str = ""
    code: str
    quantity: int = 0
    remark: str = ""


class InventoryScanRequest(BaseModel):
    code: str
    from_defect: bool = False   # 发货开关：True=强制从次品库存扣（默认 False=正品优先）


class InventoryQuantityRequest(BaseModel):
    quantity: int


class InventoryReplenishRequest(BaseModel):
    quantity: int
    box_id: Optional[int] = None   # 指定从哪个箱子扣（不传则按所有匹配箱子先进先出）


class InventoryBatchItem(BaseModel):
    code: str
    quantity: int = 0
    remark: str = ""


class InventoryBatchRequest(BaseModel):
    product_name: str = ""
    items: list[InventoryBatchItem]


def _inv_dict(i: InventoryItem) -> dict:
    return {
        "id": i.id,
        "product_name": i.product_name or "",
        "code": i.code,
        "quantity": i.quantity or 0,
        "defective_quantity": i.defective_quantity or 0,
        "remark": i.remark or "",
        "updated_at": i.updated_at.isoformat() if i.updated_at else None,
    }


# ── 店铺 (Stores) ─────────────────────────────
class StoreCreateRequest(BaseModel):
    name: str


@router.get("/stores")
async def list_stores(username: str = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """列出账号下的所有店铺。"""
    r = await db.execute(select(Store).order_by(Store.id))
    return {"stores": [{"id": s.id, "name": s.name} for s in r.scalars().all()]}


@router.post("/stores")
async def create_store(req: StoreCreateRequest, username: str = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """新增店铺（名称必填）。"""
    name = (req.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="店铺名不能为空")
    s = Store(name=name)
    db.add(s)
    await db.commit()
    await db.refresh(s)
    return {"status": "success", "store": {"id": s.id, "name": s.name}}


# ── 箱子库存 (Box inventory) ─────────────────────────────
class BoxItemIn(BaseModel):
    product_model: str = ""
    quantity: int = 0


class BoxAddRequest(BaseModel):
    box_code: str
    remark: str = ""
    items: list[BoxItemIn] = []


class BoxQuantityRequest(BaseModel):
    quantity: int


class BoxUpdateRequest(BaseModel):
    box_code: Optional[str] = None   # 箱唛编码（唯一）
    remark: Optional[str] = None     # 备注


def _box_dict(b: Box, items: list) -> dict:
    return {
        "id": b.id,
        "box_code": b.box_code,
        "remark": b.remark or "",
        "items": [{"id": i.id, "product_model": i.product_model or "", "quantity": i.quantity or 0} for i in items],
        "updated_at": b.updated_at.isoformat() if b.updated_at else None,
    }


async def _box_items(db: AsyncSession, box_id: int):
    r = await db.execute(select(BoxItem).where(BoxItem.box_id == box_id).order_by(BoxItem.id))
    return r.scalars().all()


@router.get("/boxes")
async def list_boxes(store_id: int = Query(1), username: str = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """列出当前店铺的所有箱子及里面的产品型号（按录入顺序）。"""
    r = await db.execute(select(Box).where(Box.store_id == store_id).order_by(Box.id))
    boxes = r.scalars().all()
    return {"boxes": [_box_dict(b, await _box_items(db, b.id)) for b in boxes]}


@router.post("/boxes")
async def add_box(req: BoxAddRequest, store_id: int = Query(1), username: str = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """新增一个箱子（箱唛编码在店铺内唯一）+ 里面的产品型号/初始库存；编码重复返回 400。"""
    code = (req.box_code or "").strip()
    if not code:
        raise HTTPException(status_code=400, detail="箱唛编码不能为空")
    existing = await db.execute(select(Box).where(Box.box_code == code, Box.store_id == store_id))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=400, detail=f"箱唛编码 {code} 已存在")
    box = Box(box_code=code, remark=(req.remark or "").strip(), store_id=store_id)
    db.add(box)
    await db.flush()
    for it in req.items:
        model = (it.product_model or "").strip()
        if not model:
            continue
        db.add(BoxItem(box_id=box.id, product_model=model, quantity=int(it.quantity or 0)))
    await db.commit()
    await db.refresh(box)
    return {"status": "success", "box": _box_dict(box, await _box_items(db, box.id))}


def _parse_box_excel(content: bytes, filename: str) -> dict:
    """解析「箱子库存上传模版」Excel → {"boxes":[{"box_code","remark","items"}], "file_dup":[codes]}。

    模板列：箱唛编码 / 产品型号 / 初始库存 / 备注（大小写/中英不敏感、顺序任意）。
    一个 Excel 可含多个箱子：箱唛编码非空 → 新起一箱；为空 → 沿用上一个箱唛。
    """
    from openpyxl import load_workbook

    suffix = os.path.splitext(filename or "")[1] or ".xlsx"
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    try:
        tmp.write(content)
        tmp.close()
        wb = load_workbook(tmp.name, data_only=True)
    except Exception as e:
        try:
            os.remove(tmp.name)
        except Exception:
            pass
        raise HTTPException(status_code=400, detail=f"解析失败：{e}")

    def norm(v):
        if v is None:
            return ""
        if isinstance(v, float) and v.is_integer():
            return str(int(v))
        return str(v).strip()

    model_keys = ("产品型号", "型号", "品名", "产品名称", "model", "sku")
    qty_keys = ("初始库存", "数量", "库存", "qty", "quantity")
    box_keys = ("箱唛编码", "箱唛", "箱嘜", "箱号", "箱碼", "箱码")
    remark_keys = ("备注", "備註", "備注", "remark")

    def has(v, keys):
        lv = v.lower()
        return any(k.lower() in lv for k in keys)

    boxes, by_code, file_dup = [], {}, []
    parsed_any = False
    try:
        for ws in wb.worksheets:
            rows = list(ws.iter_rows(values_only=True))
            header_idx, colmap = None, {}
            for ri, row in enumerate(rows):
                vals = [norm(x) for x in row]
                if (any(has(v, box_keys) for v in vals)
                        and any(has(v, model_keys) for v in vals)
                        and any(has(v, qty_keys) for v in vals)):
                    header_idx = ri
                    for ci, v in enumerate(vals):
                        if not v:
                            continue
                        if "box" not in colmap and has(v, box_keys):
                            colmap["box"] = ci
                        elif "model" not in colmap and has(v, model_keys):
                            colmap["model"] = ci
                        elif "qty" not in colmap and has(v, qty_keys):
                            colmap["qty"] = ci
                        elif "remark" not in colmap and has(v, remark_keys):
                            colmap["remark"] = ci
                    break
            if header_idx is None or not all(k in colmap for k in ("box", "model", "qty")):
                continue

            def getc(svals, key):
                ci = colmap.get(key)
                return svals[ci] if (ci is not None and ci < len(svals)) else ""

            current = None
            for row in rows[header_idx + 1:]:
                svals = [norm(x) for x in row]
                box_v = getc(svals, "box")
                model_v = getc(svals, "model")
                qty_raw = getc(svals, "qty")
                rem_v = getc(svals, "remark")
                if not any([box_v, model_v, qty_raw, rem_v]):
                    continue
                if box_v:
                    if box_v in by_code:
                        file_dup.append(box_v)
                        current = by_code[box_v]
                    else:
                        current = {"box_code": box_v, "remark": "", "items": []}
                        by_code[box_v] = current
                        boxes.append(current)
                if current is None:
                    continue
                if not current["remark"] and rem_v:
                    current["remark"] = rem_v
                if not model_v:
                    continue
                try:
                    q = int(float(str(qty_raw).replace(",", "").strip())) if str(qty_raw).strip() != "" else 0
                except Exception:
                    q = 0
                current["items"].append({"product_model": model_v, "quantity": q})
            if boxes:
                parsed_any = True
                break  # 使用第一个含数据的表
    finally:
        try:
            os.remove(tmp.name)
        except Exception:
            pass

    boxes = [b for b in boxes if b["items"]]
    for b in boxes:
        if not (b.get("remark") or "").strip():
            b["remark"] = "🔴未拆封"
    if not parsed_any or not boxes:
        raise HTTPException(status_code=400, detail="未解析到箱子数据，请检查 Excel 表头是否含「箱唛编码」「产品型号」「初始库存」列")
    return {"boxes": boxes, "file_dup": sorted(set(file_dup))}


@router.post("/boxes/preview-excel")
async def boxes_preview_excel(
    file: UploadFile = File(...),
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """预览导入：解析箱子上传 Excel（不创建），返回箱子清单 + 箱唛重复冲突，供前端弹窗确认。"""
    if not (file.filename or "").lower().endswith((".xlsx", ".xls")):
        raise HTTPException(status_code=400, detail="仅支持 .xlsx / .xls 文件")
    content = await file.read()
    parsed = _parse_box_excel(content, file.filename)
    boxes, file_dup = parsed["boxes"], parsed["file_dup"]
    codes = [b["box_code"] for b in boxes]
    ex = await db.execute(select(Box.box_code).where(Box.store_id == store_id, Box.box_code.in_(codes)))
    existing = sorted(set(ex.scalars().all()))
    out = [{
        "box_code": b["box_code"],
        "remark": b["remark"],
        "item_count": len(b["items"]),
        "total_qty": sum(int(i["quantity"] or 0) for i in b["items"]),
        "items": b["items"],
    } for b in boxes]
    return {"boxes": out, "file_dup": file_dup, "existing": existing, "has_conflict": bool(file_dup or existing)}


@router.post("/boxes/import-excel")
async def boxes_import_excel(
    file: UploadFile = File(...),
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """确认后导入：解析并直接创建箱子（一步到位）。箱唛编码不可重复（文件内 / 店铺内）→ 整份失败。"""
    if not (file.filename or "").lower().endswith((".xlsx", ".xls")):
        raise HTTPException(status_code=400, detail="仅支持 .xlsx / .xls 文件")
    content = await file.read()
    parsed = _parse_box_excel(content, file.filename)
    boxes, file_dup = parsed["boxes"], parsed["file_dup"]

    if file_dup:
        raise HTTPException(status_code=400, detail=f"箱唛编码在文件中重复：{'、'.join(file_dup)}，请检查后再上传")

    codes = [b["box_code"] for b in boxes]
    ex = await db.execute(select(Box.box_code).where(Box.store_id == store_id, Box.box_code.in_(codes)))
    existing = sorted(set(ex.scalars().all()))
    if existing:
        raise HTTPException(status_code=400, detail=f"箱唛编码已存在：{'、'.join(existing)}，不能重复，请检查后再上传")

    created = []
    for b in boxes:
        box = Box(box_code=b["box_code"], remark=(b["remark"] or "").strip(), store_id=store_id)
        db.add(box)
        await db.flush()
        for it in b["items"]:
            model = (it["product_model"] or "").strip()
            if not model:
                continue
            db.add(BoxItem(box_id=box.id, product_model=model, quantity=int(it["quantity"] or 0)))
        created.append(b["box_code"])
    await db.commit()
    return {"status": "success", "created": len(created), "box_codes": created}


@router.post("/boxes/{box_id}/items/{item_id}/quantity")
async def set_box_item_quantity(box_id: int, item_id: int, req: BoxQuantityRequest, store_id: int = Query(1),
                                username: str = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    # 先确认箱子属于本店铺
    br = await db.execute(select(Box).where(Box.id == box_id, Box.store_id == store_id))
    if not br.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="箱子不存在")
    r = await db.execute(select(BoxItem).where(BoxItem.id == item_id, BoxItem.box_id == box_id))
    item = r.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="产品型号不存在")
    item.quantity = int(req.quantity or 0)
    await db.commit()
    return {"status": "success", "id": item.id, "quantity": item.quantity}


@router.post("/boxes/{box_id}/update")
async def update_box(box_id: int, req: BoxUpdateRequest, store_id: int = Query(1),
                     username: str = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """编辑箱子的箱唛编码 / 备注（箱唛编码在店铺内唯一）。"""
    r = await db.execute(select(Box).where(Box.id == box_id, Box.store_id == store_id))
    box = r.scalar_one_or_none()
    if not box:
        raise HTTPException(status_code=404, detail="箱子不存在")
    if req.box_code is not None:
        code = (req.box_code or "").strip()
        if not code:
            raise HTTPException(status_code=400, detail="箱唛编码不能为空")
        ex = await db.execute(select(Box).where(Box.box_code == code, Box.store_id == store_id, Box.id != box_id))
        if ex.scalar_one_or_none():
            raise HTTPException(status_code=400, detail=f"箱唛编码 {code} 已存在")
        box.box_code = code
    if req.remark is not None:
        box.remark = (req.remark or "").strip()
    await db.commit()
    await db.refresh(box)
    return {"status": "success", "box": _box_dict(box, await _box_items(db, box_id))}


@router.post("/boxes/{box_id}/delete")
async def delete_box(box_id: int, store_id: int = Query(1), username: str = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    r = await db.execute(select(Box).where(Box.id == box_id, Box.store_id == store_id))
    box = r.scalar_one_or_none()
    if not box:
        raise HTTPException(status_code=404, detail="箱子不存在")
    for it in await _box_items(db, box_id):
        await db.delete(it)
    await db.delete(box)
    await db.commit()
    return {"status": "success"}


@router.get("/inventory/items")
async def list_inventory(store_id: int = Query(1), username: str = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """List current store's inventory items (insertion order — id asc, no re-sorting)."""
    result = await db.execute(
        select(InventoryItem).where(InventoryItem.store_id == store_id).order_by(InventoryItem.id)
    )
    items = result.scalars().all()
    return {"items": [_inv_dict(i) for i in items]}


@router.post("/inventory/items")
async def add_inventory_item(
    req: InventoryAddRequest,
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Add a new inventory item (product name + code + initial quantity, all user-defined)."""
    code = (req.code or "").strip()
    if not code:
        raise HTTPException(status_code=400, detail="编码不能为空")
    existing = await db.execute(select(InventoryItem).where(InventoryItem.code == code, InventoryItem.store_id == store_id))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=400, detail=f"编码 {code} 已存在")
    item = InventoryItem(
        store_id=store_id,
        product_name=(req.product_name or "").strip(),
        code=code,
        quantity=int(req.quantity or 0),
        remark=(req.remark or "").strip(),
    )
    db.add(item)
    await db.commit()
    await db.refresh(item)
    return {"status": "success", "item": _inv_dict(item)}


@router.post("/inventory/items/batch")
async def add_inventory_batch(
    req: InventoryBatchRequest,
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """批量添加：一个产品名 + 多行(编码/库存/备注)。

    若任一编码在当前店铺已存在（或批内重复），整批不写入，返回冲突清单让用户检查。
    """
    product_name = (req.product_name or "").strip()
    pairs = [(it, (it.code or "").strip()) for it in req.items]
    valid = [(it, c) for it, c in pairs if c]
    if not valid:
        raise HTTPException(status_code=400, detail="请至少填写一个编码")

    # 批内重复
    seen, inner_dups = set(), []
    for _, c in valid:
        if c in seen:
            inner_dups.append(c)
        seen.add(c)

    # 库内已存在（当前店铺）
    codes = [c for _, c in valid]
    existing = await db.execute(select(InventoryItem.code).where(InventoryItem.store_id == store_id, InventoryItem.code.in_(codes)))
    existing_codes = [row[0] for row in existing.all()]

    conflicts = list(dict.fromkeys(inner_dups + existing_codes))
    if conflicts:
        return {"status": "conflict", "conflicts": conflicts}

    for it, c in valid:
        db.add(InventoryItem(
            store_id=store_id,
            product_name=product_name,
            code=c,
            quantity=int(it.quantity or 0),
            remark=(it.remark or "").strip(),
        ))
    await db.commit()
    return {"status": "success", "created": len(valid)}


@router.post("/inventory/ship")
async def inventory_ship(
    req: InventoryScanRequest,
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """发货：扫描编码，正品库存 -1。

    默认（from_defect=False）：优先扣正品；正品为 0 且次品有货时自动扣次品。
    开关打开（from_defect=True）：强制从次品库存扣；次品为 0 则报错。
    """
    code = (req.code or "").strip()
    if not code:
        raise HTTPException(status_code=400, detail="编码不能为空")
    result = await db.execute(select(InventoryItem).where(InventoryItem.code == code, InventoryItem.store_id == store_id))
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail=f"未找到编码：{code}")
    good = item.quantity or 0
    defect = item.defective_quantity or 0
    from_defect = False
    if req.from_defect:
        # 开关打开：强制从次品库存扣
        if defect <= 0:
            raise HTTPException(status_code=400, detail=f"次品库存不足（{code} 次品为 0）")
        item.defective_quantity = defect - 1
        from_defect = True
    elif good > 0:
        item.quantity = good - 1
    elif defect > 0:
        item.defective_quantity = defect - 1
        from_defect = True
    else:
        raise HTTPException(status_code=400, detail=f"库存不足（{code} 正品与次品均为 0）")
    now_local = datetime.now()
    db.add(InventoryLog(
        store_id=store_id,
        code=item.code,
        product_name=item.product_name or "",
        action="ship",
        delta=-1,
        quantity_after=item.quantity or 0,
        defect_after=item.defective_quantity or 0,
        from_defect=from_defect,
        log_date=now_local.strftime("%Y-%m-%d"),
        created_at=now_local,
    ))
    await db.commit()
    await db.refresh(item)
    return {"status": "success", "item": _inv_dict(item), "delta": -1, "from_defect": from_defect}


@router.post("/inventory/return")
async def inventory_return(
    req: InventoryScanRequest,
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """退货：扫描编码，次品库存 +1（正品库存不变）。"""
    code = (req.code or "").strip()
    if not code:
        raise HTTPException(status_code=400, detail="编码不能为空")
    result = await db.execute(select(InventoryItem).where(InventoryItem.code == code, InventoryItem.store_id == store_id))
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail=f"未找到编码：{code}")
    item.defective_quantity = (item.defective_quantity or 0) + 1
    now_local = datetime.now()
    db.add(InventoryLog(
        store_id=store_id,
        code=item.code,
        product_name=item.product_name or "",
        action="return",
        delta=1,
        quantity_after=item.quantity or 0,
        defect_after=item.defective_quantity,
        log_date=now_local.strftime("%Y-%m-%d"),
        created_at=now_local,
    ))
    await db.commit()
    await db.refresh(item)
    return {"status": "success", "item": _inv_dict(item), "delta": 1}


@router.post("/inventory/items/{item_id}/quantity")
async def set_inventory_quantity(
    item_id: int,
    req: InventoryQuantityRequest,
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """手动改动：直接设置某编码的正品库存。"""
    result = await db.execute(select(InventoryItem).where(InventoryItem.id == item_id, InventoryItem.store_id == store_id))
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="库存项不存在")
    item.quantity = int(req.quantity)
    await db.commit()
    await db.refresh(item)
    return {"status": "success", "item": _inv_dict(item)}


@router.post("/inventory/items/{item_id}/defect")
async def set_inventory_defect(
    item_id: int,
    req: InventoryQuantityRequest,
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """手动改动：直接设置某编码的次品库存。"""
    result = await db.execute(select(InventoryItem).where(InventoryItem.id == item_id, InventoryItem.store_id == store_id))
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="库存项不存在")
    item.defective_quantity = int(req.quantity)
    await db.commit()
    await db.refresh(item)
    return {"status": "success", "item": _inv_dict(item)}


@router.post("/inventory/items/{item_id}/replenish")
async def replenish_from_boxes(
    item_id: int,
    req: InventoryReplenishRequest,
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """从「箱子库存」调拨：按产品编码匹配箱子内的产品型号，扣减箱子库存并加到正品库存。

    - 匹配规则：库存编码 == 箱子内「产品型号」字符串（精确匹配，忽略首尾空格）
    - 传 box_id：只从指定箱子扣；不传：按当前店铺内所有匹配箱子先进先出
    - 无对应型号 / 库存不足 → 400 报错
    - 成功时写入操作日志（action=transfer 调拨）
    """
    result = await db.execute(select(InventoryItem).where(InventoryItem.id == item_id, InventoryItem.store_id == store_id))
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="库存项不存在")
    qty = int(req.quantity or 0)
    if qty <= 0:
        raise HTTPException(status_code=400, detail="调拨数量必须大于 0")

    code = (item.code or "").strip()
    box_code = None
    if req.box_id is not None:
        # 指定箱唛：只从该箱子扣（且必须是本店铺的箱子）
        br = await db.execute(select(Box).where(Box.id == req.box_id, Box.store_id == store_id))
        box = br.scalar_one_or_none()
        if not box:
            raise HTTPException(status_code=404, detail="箱子不存在")
        box_code = box.box_code
        r = await db.execute(
            select(BoxItem).where(BoxItem.box_id == req.box_id, BoxItem.product_model == code).order_by(BoxItem.id)
        )
        matched = r.scalars().all()
        available = sum(int(b.quantity or 0) for b in matched)
        if available <= 0:
            raise HTTPException(status_code=400, detail=f"箱子 {box_code} 中没有型号 {code} 的库存")
        if available < qty:
            raise HTTPException(status_code=400, detail=f"箱子 {box_code} 库存不足（{available}，需调拨 {qty}）")
    else:
        # 未指定：当前店铺内所有匹配该型号的箱子，先进先出
        r = await db.execute(
            select(BoxItem).join(Box, Box.id == BoxItem.box_id)
            .where(Box.store_id == store_id, BoxItem.product_model == code)
            .order_by(BoxItem.id)
        )
        matched = r.scalars().all()
        available = sum(int(b.quantity or 0) for b in matched)
        if available <= 0:
            raise HTTPException(status_code=400, detail=f"箱子库存中没有型号 {code} 的库存")
        if available < qty:
            raise HTTPException(status_code=400, detail=f"箱子库存不足（{code} 箱子库存 {available}，需调拨 {qty}）")

    # 扣减箱子库存（按录入顺序先进先出）
    remaining = qty
    for b in matched:
        if remaining <= 0:
            break
        take = min(int(b.quantity or 0), remaining)
        b.quantity = int(b.quantity or 0) - take
        remaining -= take

    item.quantity = (item.quantity or 0) + qty
    now_local = datetime.now()
    db.add(InventoryLog(
        store_id=store_id,
        code=item.code,
        product_name=item.product_name or "",
        action="transfer",
        delta=qty,
        quantity_after=item.quantity,
        defect_after=item.defective_quantity or 0,
        box_id=req.box_id,
        box_code=box_code,
        log_date=now_local.strftime("%Y-%m-%d"),
        created_at=now_local,
    ))
    await db.commit()
    await db.refresh(item)
    return {"status": "success", "item": _inv_dict(item), "added": qty, "box_code": box_code, "box_remaining": available - qty}


@router.post("/inventory/items/{item_id}/delete")
async def delete_inventory_item(
    item_id: int,
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """删除某编码库存项。"""
    result = await db.execute(select(InventoryItem).where(InventoryItem.id == item_id, InventoryItem.store_id == store_id))
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="库存项不存在")
    await db.delete(item)
    await db.commit()
    return {"status": "success"}


# ── 产品标签文件（上架库存「编码」列的标签上传/下载，按编码一份，可覆盖）──
INVENTORY_LABEL_DIR = "/home/admin/wbtools/backend/uploads/labels/"


def _safe_label_path(filename: str) -> str:
    base = os.path.basename(filename or "")
    return os.path.join(INVENTORY_LABEL_DIR, base)


@router.get("/inventory/labels")
async def list_product_labels(store_id: int = Query(1), username: str = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """返回本店铺所有编码的标签文件映射，供上架库存列表按编码显示「下载/上传」入口。"""
    r = await db.execute(select(ProductLabel).where(ProductLabel.store_id == store_id))
    out = {}
    for pl in r.scalars().all():
        if (pl.code or "") and pl.filename:
            out[pl.code] = {"original_name": pl.original_name or pl.filename, "has": True}
    return {"labels": out}


@router.post("/inventory/labels/upload")
async def upload_product_label(
    code: str = Form(...),
    product_name: str = Form(""),
    file: UploadFile = File(...),
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """给某个编码上传/覆盖标签文件：写新文件、更新记录、删旧物理文件。"""
    key = (code or "").strip()
    if not key:
        raise HTTPException(status_code=400, detail="编码不能为空")
    if not (file and (file.filename or "").strip()):
        raise HTTPException(status_code=400, detail="请选择文件")
    name = (product_name or "").strip()
    os.makedirs(INVENTORY_LABEL_DIR, exist_ok=True)
    orig = file.filename.strip()
    stored = f"{uuid.uuid4()}_{orig}"
    content = await file.read()
    with open(_safe_label_path(stored), "wb") as f:
        f.write(content)
    r = await db.execute(select(ProductLabel).where(ProductLabel.store_id == store_id, ProductLabel.code == key))
    old = r.scalar_one_or_none()
    old_fn = old.filename if old else None
    if old:
        old.filename = stored
        old.original_name = orig
        if name:
            old.product_name = name
    else:
        db.add(ProductLabel(store_id=store_id, code=key, product_name=name or None, filename=stored, original_name=orig))
    await db.commit()
    if old_fn and old_fn != stored:
        fp = _safe_label_path(old_fn)
        if os.path.exists(fp):
            try:
                os.remove(fp)
            except Exception:
                pass
    return {"status": "success", "original_name": orig}


@router.get("/inventory/labels/download")
async def download_product_label(code: str = Query(...), store_id: int = Query(1), username: str = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """下载某个编码的标签文件。"""
    key = (code or "").strip()
    r = await db.execute(select(ProductLabel).where(ProductLabel.store_id == store_id, ProductLabel.code == key))
    pl = r.scalar_one_or_none()
    if not pl or not pl.filename:
        raise HTTPException(status_code=404, detail="该编码暂无标签文件")
    fp = _safe_label_path(pl.filename)
    if not os.path.exists(fp):
        raise HTTPException(status_code=404, detail="文件已丢失")
    dl = pl.original_name or pl.filename
    return FileResponse(fp, filename=dl, headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(dl)}"})


@router.post("/inventory/labels/delete")
async def delete_product_label(code: str = Query(...), store_id: int = Query(1), username: str = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """删除某编码的标签文件（删记录 + 物理文件），删除后可重新上传。"""
    key = (code or "").strip()
    r = await db.execute(select(ProductLabel).where(ProductLabel.store_id == store_id, ProductLabel.code == key))
    pl = r.scalar_one_or_none()
    if not pl:
        raise HTTPException(status_code=404, detail="该编码暂无标签文件")
    fn = pl.filename or ""
    await db.delete(pl)
    await db.commit()
    if fn:
        fp = _safe_label_path(fn)
        if os.path.exists(fp):
            try:
                os.remove(fp)
            except Exception:
                pass
    return {"status": "success"}


# ── 诚信标签（上架库存「编码」列：上传 PDF，一页一个标签，打印一次作废一个）──
HONESTY_LABEL_DIR = "/home/admin/wbtools/backend/uploads/honesty_labels/"
HONESTY_MAX_SIZE = 100 * 1024 * 1024   # 100MB


def _safe_honesty_path(filename: str) -> str:
    return os.path.join(HONESTY_LABEL_DIR, os.path.basename(filename or ""))


def _pdf_page_count(path: str) -> int:
    import pymupdf
    with pymupdf.open(path) as doc:
        return int(doc.page_count)


@router.get("/inventory/honesty-labels")
async def list_honesty_labels(store_id: int = Query(1), username: str = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """返回本店铺各编码的诚信标签用量：总数 / 已打印 / 剩余。"""
    r = await db.execute(select(HonestyLabel).where(HonestyLabel.store_id == store_id))
    out = {}
    for hl in r.scalars().all():
        if not (hl.code and hl.filename):
            continue
        total = int(hl.total_pages or 0)
        used = int(hl.used_pages or 0)
        out[hl.code] = {
            "has": True,
            "total": total,
            "used": used,
            "remaining": max(0, total - used),
            "original_name": hl.original_name or hl.filename,
        }
    return {"labels": out}


@router.post("/inventory/honesty-labels/upload")
async def upload_honesty_label(
    code: str = Form(...),
    product_name: str = Form(""),
    file: UploadFile = File(...),
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """上传/重新上传某编码的诚信标签 PDF：统计页数（=标签数），重置已打印计数，删除旧文件。"""
    key = (code or "").strip()
    if not key:
        raise HTTPException(status_code=400, detail="编码不能为空")
    name = (product_name or "").strip()
    orig = (file.filename or "").strip()
    if not orig:
        raise HTTPException(status_code=400, detail="请选择 PDF 文件")
    if not orig.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="只支持 PDF 文件")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="文件为空")
    if len(content) > HONESTY_MAX_SIZE:
        raise HTTPException(status_code=400, detail="文件过大（上限 100MB）")

    os.makedirs(HONESTY_LABEL_DIR, exist_ok=True)
    stored = f"{uuid.uuid4().hex}_{orig}"
    fp = _safe_honesty_path(stored)
    with open(fp, "wb") as f:
        f.write(content)

    try:
        pages = _pdf_page_count(fp)
    except Exception:
        try:
            os.remove(fp)
        except Exception:
            pass
        raise HTTPException(status_code=400, detail="PDF 无法解析，请检查文件")
    if pages <= 0:
        try:
            os.remove(fp)
        except Exception:
            pass
        raise HTTPException(status_code=400, detail="PDF 没有可打印的页面")

    r = await db.execute(select(HonestyLabel).where(HonestyLabel.store_id == store_id, HonestyLabel.code == key))
    row = r.scalar_one_or_none()
    old_fn = row.filename if row else None
    if row:
        row.filename = stored
        row.original_name = orig
        row.total_pages = pages
        row.used_pages = 0
        if name:
            row.product_name = name
    else:
        db.add(HonestyLabel(store_id=store_id, code=key, product_name=name or None, filename=stored,
                            original_name=orig, total_pages=pages, used_pages=0))
    await db.commit()
    if old_fn and old_fn != stored:
        op = _safe_honesty_path(old_fn)
        if os.path.exists(op):
            try:
                os.remove(op)
            except Exception:
                pass
    return {"status": "success", "total": pages, "used": 0, "remaining": pages, "original_name": orig}


@router.get("/inventory/honesty-labels/print")
async def print_honesty_label(
    code: str = Query(...),
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """取下一张未使用的标签（第 used+1 页），渲染成 PNG 返回，并把该标签标记为已作废。"""
    key = (code or "").strip()
    r = await db.execute(select(HonestyLabel).where(HonestyLabel.store_id == store_id, HonestyLabel.code == key))
    row = r.scalar_one_or_none()
    if not row or not row.filename:
        raise HTTPException(status_code=404, detail="该编码暂无诚信标签，请先上传 PDF")

    total = int(row.total_pages or 0)
    used = int(row.used_pages or 0)
    if total <= 0:
        raise HTTPException(status_code=400, detail="诚信标签已用完，请重新上传新的 PDF 文件")
    if used >= total:
        raise HTTPException(status_code=400, detail="诚信标签已用完，请重新上传新的 PDF 文件")

    fp = _safe_honesty_path(row.filename)
    if not os.path.exists(fp):
        raise HTTPException(status_code=404, detail="标签文件已丢失，请重新上传")

    page_no = used + 1
    try:
        import pymupdf
        with pymupdf.open(fp) as doc:
            if page_no > doc.page_count:
                row.total_pages = doc.page_count
                await db.commit()
                raise HTTPException(status_code=400, detail="标签已用完，请重新上传新的 PDF 文件")
            pix = doc.load_page(used).get_pixmap(dpi=300)
            png = pix.tobytes("png")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=500, detail="标签渲染失败，请重试")

    # 打印即作废：该标签消耗掉
    row.used_pages = page_no
    await db.commit()
    remaining = max(0, total - page_no)
    return StreamingResponse(
        io.BytesIO(png),
        media_type="image/png",
        headers={
            "X-Label-Total": str(total),
            "X-Label-Used": str(page_no),
            "X-Label-Remaining": str(remaining),
            "X-Label-Index": str(page_no),
            "Cache-Control": "no-store",
        },
    )


@router.post("/inventory/honesty-labels/delete")
async def delete_honesty_label(code: str = Query(...), store_id: int = Query(1), username: str = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """删除某编码的诚信标签（删记录 + 物理文件），删除后可重新上传。"""
    key = (code or "").strip()
    r = await db.execute(select(HonestyLabel).where(HonestyLabel.store_id == store_id, HonestyLabel.code == key))
    row = r.scalar_one_or_none()
    if not row:
        raise HTTPException(status_code=404, detail="该编码暂无诚信标签")
    fn = row.filename or ""
    await db.delete(row)
    await db.commit()
    if fn:
        fp = _safe_honesty_path(fn)
        if os.path.exists(fp):
            try:
                os.remove(fp)
            except Exception:
                pass
    return {"status": "success"}


@router.get("/inventory/export")
async def export_inventory(store_id: int = Query(1), username: str = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """导出库存统计为 Excel（产品名 / 编码 / 正品库存 / 次品库存 / 备注），顺序与页面一致（录入顺序）。"""
    result = await db.execute(
        select(InventoryItem).where(InventoryItem.store_id == store_id).order_by(InventoryItem.id)
    )
    items = result.scalars().all()

    wb = Workbook()
    ws = wb.active
    ws.title = "库存统计"
    ws.append(["产品名", "编码", "正品库存", "次品库存", "备注"])
    style_header(ws)
    for it in items:
        ws.append([it.product_name or "", it.code, int(it.quantity or 0), int(it.defective_quantity or 0), it.remark or ""])
    auto_width(ws)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    fname = "库存统计_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(fname)},
    )


@router.get("/boxes/export")
async def export_boxes(store_id: int = Query(1), username: str = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """导出箱子库存为 Excel（箱唛编码 / 产品型号 / 初始库存 / 备注），按录入顺序。每行一条型号，箱唛/备注重复填写便于筛选。"""
    r = await db.execute(select(Box).where(Box.store_id == store_id).order_by(Box.id))
    boxes = r.scalars().all()

    wb = Workbook()
    ws = wb.active
    ws.title = "箱子库存"
    ws.append(["箱唛编码", "产品型号", "初始库存", "备注"])
    style_header(ws)
    for b in boxes:
        items = await _box_items(db, b.id)
        if not items:
            ws.append([b.box_code, "", 0, b.remark or ""])
        else:
            for it in items:
                ws.append([b.box_code, it.product_model or "", int(it.quantity or 0), b.remark or ""])
    auto_width(ws)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    fname = "箱子库存_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(fname)},
    )


@router.get("/boxes/export-style")
async def export_boxes_style(store_id: int = Query(1), username: str = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """导出「款式库存汇总」看板数据为 Excel（款式 / 产品型号 / 库存数量）。

    按款式聚合所有箱内同型号库存：款式 = 型号开头英文组合（破折号前 / 数字前的字母，如
    FEDYH-15-L→FEDYH，SHGY20251500→SHGY）。每个款式附「款式小计」行，末尾附总计行。
    """
    import re as _re

    def _style_key(model: str) -> str:
        m = (model or "").strip()
        if not m:
            return "其他"
        dash = m.find("-")
        seg = m[:dash] if dash >= 0 else m
        mm = _re.match(r"^[A-Za-z]+", seg)
        return ((mm.group(0) if mm else seg) or m).upper()

    r = await db.execute(select(Box).where(Box.store_id == store_id).order_by(Box.id))
    boxes = r.scalars().all()

    agg = {}      # style_key -> {"total": int, "models": {model: qty}, "order": [model...]}
    order = []    # 保持款式首次出现顺序
    for b in boxes:
        items = await _box_items(db, b.id)
        for it in items:
            model = (it.product_model or "").strip()
            if not model:
                continue
            key = _style_key(model)
            qty = int(it.quantity or 0)
            g = agg.get(key)
            if g is None:
                g = {"total": 0, "models": {}, "order": []}
                agg[key] = g
                order.append(key)
            g["total"] += qty
            if model not in g["models"]:
                g["models"][model] = 0
                g["order"].append(model)
            g["models"][model] += qty

    wb = Workbook()
    ws = wb.active
    ws.title = "款式库存汇总"
    ws.append(["款式", "产品型号", "库存数量"])
    style_header(ws)
    bold = Font(bold=True)
    sub_fill = PatternFill("solid", fgColor="F2F2F2")
    grand = 0
    for key in order:
        g = agg[key]
        for model in g["order"]:
            ws.append([key, model, int(g["models"][model])])
        # 款式小计行
        ws.append([key, "款式小计", int(g["total"])])
        for cell in ws[ws.max_row]:
            cell.font = bold
            cell.fill = sub_fill
        grand += g["total"]
    ws.append(["合计", "", int(grand)])
    for cell in ws[ws.max_row]:
        cell.font = bold
    auto_width(ws)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    fname = "款式库存汇总_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(fname)},
    )


@router.get("/boxes/in-transit")
async def boxes_in_transit(
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """在途库存明细（「运输中」运单）：供「箱子库存」款式看板关联展示「在途」数量。

    关联键：在途明细的 `barcode`（型号码，如 SHLD-15-L）== 箱内 `product_model`。
    返回当前店铺所有「运输中」运单下的明细行，前端按型号码 / 款式聚合。
    """
    rows = await db.execute(
        select(InboundItem, InboundWaybill)
        .join(InboundWaybill, InboundItem.waybill_id == InboundWaybill.id)
        .where(InboundWaybill.store_id == store_id, InboundWaybill.status == "运输中")
        .order_by(InboundWaybill.id, InboundItem.row_order, InboundItem.id)
    )
    items = []
    for it, w in rows.all():
        items.append({
            "model": (it.barcode or "").strip(),      # 型号码，如 SHLD-15-L
            "box_code": it.box_code or "",
            "product_name": it.product_name or "",
            "size": it.size or "",
            "quantity": int(it.quantity or 0),
            "waybill_id": w.id,
            "waybill_no": w.waybill_no or "",
            "ship_date": w.ship_date or "",
            "provider": w.provider or "",
        })
    return {"items": items}


# ── Inventory logs (操作日志：发货 / 退货，按天统计与查询) ──────────────

def _inv_log_dict(l: InventoryLog) -> dict:
    return {
        "id": l.id,
        "time": l.created_at.strftime("%H:%M:%S") if l.created_at else "",
        "product_name": l.product_name or "",
        "code": l.code or "",
        "action": l.action or "",
        "delta": l.delta or 0,
        "quantity_after": l.quantity_after if l.quantity_after is not None else 0,
        "defect_after": l.defect_after if l.defect_after is not None else 0,
        "from_defect": bool(l.from_defect),
        "box_code": l.box_code or "",
    }


@router.get("/inventory/logs")
async def list_inventory_logs(
    date: Optional[str] = Query(None),
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """按天查询发货 / 退货 / 调拨操作日志并统计（限当前店铺）。

    - `date` 省略时默认「今天」（服务器本地日期）
    - 返回当日每笔明细 + 按编码汇总 + 当日合计 + 有记录的日期列表
    """
    today = datetime.now().strftime("%Y-%m-%d")
    day = (date or "").strip() or today

    # 有记录的日期（供前端快速切换，限当前店铺）
    dres = await db.execute(
        select(InventoryLog.log_date).where(InventoryLog.store_id == store_id)
        .distinct().order_by(desc(InventoryLog.log_date))
    )
    dates = [r[0] for r in dres.all() if r[0]]

    result = await db.execute(
        select(InventoryLog).where(InventoryLog.store_id == store_id, InventoryLog.log_date == day).order_by(InventoryLog.id)
    )
    logs = result.scalars().all()

    ship = sum(1 for l in logs if l.action == "ship")
    ret = sum(1 for l in logs if l.action == "return")
    transfer = sum((l.delta or 0) for l in logs if l.action == "transfer")
    outbound = sum(1 for l in logs if l.action == "outbound")

    # 按编码汇总（保持首次出现顺序；送仓出库记录箱子库存，非编码库存，跳过汇总）
    agg, order = {}, []
    for l in logs:
        if l.action == "outbound":
            continue
        c = l.code or ""
        if c not in agg:
            agg[c] = {
                "product_name": l.product_name or "",
                "code": c,
                "ship": 0, "return": 0, "transfer": 0,
                "quantity_after": l.quantity_after,
                "defect_after": l.defect_after,
            }
            order.append(c)
        if l.action == "ship":
            agg[c]["ship"] += 1
        elif l.action == "return":
            agg[c]["return"] += 1
        elif l.action == "transfer":
            agg[c]["transfer"] += (l.delta or 0)
        if l.quantity_after is not None:
            agg[c]["quantity_after"] = l.quantity_after
        if l.defect_after is not None:
            agg[c]["defect_after"] = l.defect_after
    by_code = [agg[c] for c in order]

    return {
        "date": day,
        "today": today,
        "dates": dates,
        "summary": {"ship": ship, "return": ret, "transfer": transfer, "outbound": outbound, "net": ret + transfer - ship, "total": len(logs)},
        "items": [_inv_log_dict(l) for l in logs],
        "by_code": by_code,
    }


@router.post("/inventory/logs/{log_id}/delete")
async def delete_inventory_log(
    log_id: int,
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """删除一条「调拨」日志，并回滚库存：正品 -delta，数量加回来源箱唛。

    - 仅允许删除 action == 'transfer' 的日志；发货 / 退货一律拒绝（400）
    - 来源箱子或型号已不存在时，仅回滚正品库存
    """
    r = await db.execute(select(InventoryLog).where(InventoryLog.id == log_id, InventoryLog.store_id == store_id))
    log = r.scalar_one_or_none()
    if not log:
        raise HTTPException(status_code=404, detail="日志不存在")
    if log.action != "transfer":
        raise HTTPException(status_code=400, detail="只有调拨记录可以删除")

    delta = int(log.delta or 0)
    code = (log.code or "").strip()

    # 1) 回滚正品库存（限当前店铺）
    if code:
        ir = await db.execute(select(InventoryItem).where(InventoryItem.code == code, InventoryItem.store_id == store_id))
        item = ir.scalar_one_or_none()
        if item:
            item.quantity = max(0, (item.quantity or 0) - delta)

    # 2) 把数量加回来源箱唛
    if log.box_id is not None and delta > 0 and code:
        br = await db.execute(select(Box).where(Box.id == log.box_id))
        box = br.scalar_one_or_none()
        if box:
            bir = await db.execute(
                select(BoxItem).where(BoxItem.box_id == log.box_id, BoxItem.product_model == code).order_by(BoxItem.id)
            )
            bmatches = bir.scalars().all()
            if bmatches:
                bmatches[0].quantity = int(bmatches[0].quantity or 0) + delta
            else:
                db.add(BoxItem(box_id=log.box_id, product_model=code, quantity=delta))

    await db.delete(log)
    await db.commit()
    return {"status": "success"}


# ── 在库库存（在途运单：上传装箱模板 → 汇总+明细，确认到货 / 下载原始文件）──

INBOUND_DIR = "/home/admin/wbtools/backend/uploads/inbound/"


def _parse_inbound_workbook(path: str) -> dict:
    """解析装箱模板 Excel，返回 {"summary": {...}, "items": [...]}。

    兼容两种布局：
    - 两页：`数据汇总`（标签/值成对）+ `数据明细`（表头 箱唛/品名/条形码/尺码/数量）
    - 单页合并：顶部汇总块 + 下方明细表
    明细中箱唛为空表示沿用上一个箱，空行作为箱组分隔（跳过）。
    """
    from openpyxl import load_workbook

    wb = load_workbook(path, data_only=True)
    names = wb.sheetnames or []

    def pick(*keys):
        for n in names:
            for k in keys:
                if k in n:
                    return wb[n]
        return None

    summary_ws = pick("汇总", "匯總") or (wb[names[0]] if names else None)
    detail_ws = pick("明细", "明細") or (wb[names[0]] if names else None)

    def norm(v):
        if v is None:
            return ""
        if isinstance(v, float) and v.is_integer():
            return str(int(v))
        return str(v).strip()

    # 1) 汇总：扫描单元格，命中标签则取右侧相邻单元格为值
    label_map = {
        "日期": "ship_date", "時間": "ship_date", "时间": "ship_date",
        "运单号": "waybill_no", "運單號": "waybill_no", "运单": "waybill_no",
        "重量kg": "weight", "重量/kg": "weight", "重量": "weight",
        "件数": "pieces", "件數": "pieces",
        "方数m³": "volume", "方数": "volume", "方數": "volume", "体积": "volume", "立方": "volume",
        "服务商": "provider", "服務商": "provider", "物流商": "provider",
        "备注": "remark", "備註": "remark", "備注": "remark", "备注说明": "remark",
    }
    summary = {}
    if summary_ws is not None:
        for row in summary_ws.iter_rows(values_only=True):
            cells = list(row)
            for ci, c in enumerate(cells):
                if c is None:
                    continue
                key = label_map.get(str(c).strip())
                if key and key not in summary and ci + 1 < len(cells):
                    val = norm(cells[ci + 1])
                    if val:
                        summary[key] = val

    # 2) 明细：定位表头行（含 箱唛 且 数量），按表头列名映射读取
    items = []
    rows = list(detail_ws.iter_rows(values_only=True)) if detail_ws is not None else []
    header_idx = None
    colmap = {}
    for ri, row in enumerate(rows):
        vals = [norm(x) for x in row]
        joined = "".join(vals)
        if ("箱唛" in joined or "箱嘜" in joined) and ("数量" in joined or "數量" in joined):
            header_idx = ri
            for ci, v in enumerate(vals):
                if "箱唛" in v or "箱嘜" in v:
                    colmap["box"] = ci
                elif "品名" in v or "品項" in v:
                    colmap["name"] = ci
                elif "条形码" in v or "條形碼" in v or "条码" in v or "编码" in v:
                    colmap["barcode"] = ci
                elif "尺码" in v or "尺碼" in v or "尺寸" in v:
                    colmap["size"] = ci
                elif "数量" in v or "數量" in v:
                    colmap["qty"] = ci
            break

    if header_idx is not None and "qty" in colmap:
        def getc(vals, key):
            ci = colmap.get(key)
            return vals[ci] if (ci is not None and ci < len(vals)) else ""

        current_box = ""
        for row in rows[header_idx + 1:]:
            svals = [norm(x) for x in row]
            box_v = getc(svals, "box")
            name_v = getc(svals, "name")
            bar_v = getc(svals, "barcode")
            size_v = getc(svals, "size")
            qty_raw = getc(svals, "qty")
            # 跳过全空的分隔行
            if not any([box_v, name_v, bar_v, size_v, qty_raw]):
                continue
            if box_v:
                current_box = box_v
            try:
                q = int(float(str(qty_raw).replace(",", "").strip())) if str(qty_raw).strip() != "" else 0
            except Exception:
                q = 0
            # 无有效内容（无品名/条码/尺码且数量为0）的行视为分隔，跳过
            if not name_v and not bar_v and not size_v and q == 0:
                continue
            items.append({
                "box_code": box_v or current_box,
                "product_name": name_v,
                "barcode": bar_v,
                "size": size_v,
                "quantity": q,
            })

    return {"summary": summary, "items": items}


def _inbound_dict(w, item_count=0, total_qty=0) -> dict:
    return {
        "id": w.id,
        "waybill_no": w.waybill_no or "",
        "ship_date": w.ship_date or "",
        "weight": w.weight or "",
        "pieces": w.pieces or "",
        "volume": w.volume or "",
        "provider": w.provider or "",
        "remark": w.remark or "",
        "status": w.status or "运输中",
        "filename": w.filename or "",
        "created_at": w.created_at.strftime("%Y-%m-%d %H:%M") if w.created_at else "",
        "completed_at": w.completed_at.strftime("%Y-%m-%d %H:%M") if w.completed_at else "",
        "item_count": item_count,
        "total_qty": total_qty,
    }


def _inbound_item_dict(i) -> dict:
    return {
        "id": i.id,
        "box_code": i.box_code or "",
        "product_name": i.product_name or "",
        "barcode": i.barcode or "",
        "size": i.size or "",
        "quantity": int(i.quantity or 0),
    }


@router.post("/inbound/upload")
async def inbound_upload(
    file: UploadFile = File(...),
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """上传装箱模板文件（xlsx）：解析汇总与明细，生成一条在途运单，并保留原始文件供原封不动下载。"""
    if not (file.filename or "").lower().endswith((".xlsx", ".xls")):
        raise HTTPException(status_code=400, detail="仅支持 .xlsx / .xls 文件")
    os.makedirs(INBOUND_DIR, exist_ok=True)
    file_path = os.path.join(INBOUND_DIR, f"{uuid.uuid4()}_{file.filename}")
    content = await file.read()
    with open(file_path, "wb") as f:
        f.write(content)

    try:
        parsed = _parse_inbound_workbook(file_path)
    except Exception as e:
        try:
            os.remove(file_path)
        except Exception:
            pass
        raise HTTPException(status_code=400, detail=f"解析失败：{e}")

    summary = parsed["summary"]
    items = parsed["items"]
    if not items:
        try:
            os.remove(file_path)
        except Exception:
            pass
        raise HTTPException(status_code=400, detail="未解析到明细数据，请检查模板格式（需含 箱唛/品名/条形码/尺码/数量 表头）")

    # 运单号唯一：同一店铺下运单号重复则拒绝，提示用户自行检查
    waybill_no = (summary.get("waybill_no") or "").strip()
    if waybill_no:
        dup = await db.execute(
            select(InboundWaybill.id).where(
                InboundWaybill.store_id == store_id,
                InboundWaybill.waybill_no == waybill_no,
            )
        )
        if dup.scalar_one_or_none() is not None:
            try:
                os.remove(file_path)
            except Exception:
                pass
            raise HTTPException(status_code=400, detail=f"运单号「{waybill_no}」已存在，请检查模板（运单号不可重复）后重新上传")

    w = InboundWaybill(
        store_id=store_id,
        waybill_no=waybill_no,
        ship_date=summary.get("ship_date", ""),
        weight=summary.get("weight", ""),
        pieces=summary.get("pieces", ""),
        volume=summary.get("volume", ""),
        provider=summary.get("provider", ""),
        remark=summary.get("remark", ""),
        status="运输中",
        filename=file.filename,
        file_path=file_path,
    )
    db.add(w)
    await db.flush()
    for idx, it in enumerate(items):
        db.add(InboundItem(
            waybill_id=w.id,
            box_code=it["box_code"],
            product_name=it["product_name"],
            barcode=it["barcode"],
            size=it["size"],
            quantity=it["quantity"],
            row_order=idx,
        ))
    await db.commit()
    await db.refresh(w)
    return {"status": "success", "id": w.id, "waybill_no": w.waybill_no, "items": len(items)}


@router.get("/inbound/list")
async def inbound_list(
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """在途运单列表（限当前店铺），含数据汇总 + 运单状态 + 明细条数/总数量。"""
    r = await db.execute(
        select(InboundWaybill).where(InboundWaybill.store_id == store_id).order_by(desc(InboundWaybill.id))
    )
    rows = r.scalars().all()
    out = []
    for w in rows:
        cnt = await db.execute(select(func.count(InboundItem.id)).where(InboundItem.waybill_id == w.id))
        qty = await db.execute(select(func.coalesce(func.sum(InboundItem.quantity), 0)).where(InboundItem.waybill_id == w.id))
        out.append(_inbound_dict(w, int(cnt.scalar() or 0), int(qty.scalar() or 0)))
    return {"waybills": out}


@router.get("/inbound/active-count")
async def inbound_active_count(
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """运输中的在途运单数量（可作角标提示）。"""
    r = await db.execute(
        select(func.count(InboundWaybill.id)).where(
            InboundWaybill.store_id == store_id, InboundWaybill.status == "运输中"
        )
    )
    return {"count": int(r.scalar() or 0)}


@router.get("/inbound/{wid}")
async def inbound_detail(
    wid: int,
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """单个运单的形状 + 明细（按原始行顺序）。"""
    w = await db.get(InboundWaybill, wid)
    if not w or w.store_id != store_id:
        raise HTTPException(status_code=404, detail="运单不存在")
    ir = await db.execute(
        select(InboundItem).where(InboundItem.waybill_id == wid).order_by(InboundItem.row_order, InboundItem.id)
    )
    items = ir.scalars().all()
    total_qty = sum(int(i.quantity or 0) for i in items)
    return {
        "waybill": _inbound_dict(w, len(items), total_qty),
        "items": [_inbound_item_dict(i) for i in items],
    }


@router.post("/inbound/{wid}/confirm")
async def inbound_confirm(
    wid: int,
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """确认到货：将运单状态置为「已完成」。"""
    w = await db.get(InboundWaybill, wid)
    if not w or w.store_id != store_id:
        raise HTTPException(status_code=404, detail="运单不存在")
    w.status = "已完成"
    w.completed_at = datetime.utcnow()
    await db.commit()
    return {"status": "success"}


@router.get("/inbound/{wid}/download")
async def inbound_download(
    wid: int,
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """下载该运单上传时的原始文件（原封不动）。"""
    w = await db.get(InboundWaybill, wid)
    if not w or w.store_id != store_id:
        raise HTTPException(status_code=404, detail="运单不存在")
    if not w.file_path or not os.path.exists(w.file_path):
        raise HTTPException(status_code=404, detail="原始文件已不存在")
    return FileResponse(
        w.file_path,
        filename=w.filename or "装箱模板.xlsx",
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@router.post("/inbound/{wid}/delete")
async def inbound_delete(
    wid: int,
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """删除在途运单（上传有误时使用）：连带删除明细与已上传的原始文件。"""
    w = await db.get(InboundWaybill, wid)
    if not w or w.store_id != store_id:
        raise HTTPException(status_code=404, detail="运单不存在")
    file_path = w.file_path
    await db.execute(delete(InboundItem).where(InboundItem.waybill_id == wid))
    await db.delete(w)
    await db.commit()
    if file_path and os.path.exists(file_path):
        try:
            os.remove(file_path)
        except Exception:
            pass
    return {"status": "success"}


class InboundUpdateRequest(BaseModel):
    ship_date: str = None
    waybill_no: str = None
    remark: str = None


@router.post("/inbound/{wid}/update")
async def inbound_update(
    wid: int,
    req: InboundUpdateRequest,
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """编辑在途运单（仅「运输中」可改）：可修改 日期 / 运单号 / 备注。
    运单号在同一店铺内保持唯一（排除自身）。已完成运单不可编辑。"""
    w = await db.get(InboundWaybill, wid)
    if not w or w.store_id != store_id:
        raise HTTPException(status_code=404, detail="运单不存在")
    if (w.status or "") == "已完成":
        raise HTTPException(status_code=400, detail="已完成的运单不可编辑")

    if req.waybill_no is not None:
        new_no = (req.waybill_no or "").strip()
        if new_no and new_no != (w.waybill_no or ""):
            dup = await db.execute(
                select(InboundWaybill.id).where(
                    InboundWaybill.store_id == store_id,
                    InboundWaybill.waybill_no == new_no,
                    InboundWaybill.id != wid,
                )
            )
            if dup.scalar_one_or_none() is not None:
                raise HTTPException(status_code=400, detail=f"运单号「{new_no}」已存在，不可重复")
        w.waybill_no = new_no
    if req.ship_date is not None:
        w.ship_date = (req.ship_date or "").strip()
    if req.remark is not None:
        w.remark = (req.remark or "").strip()

    await db.commit()
    return {"status": "success"}


# ═══════════════════════════════════════════════════════════
# 送仓计划（Delivery Plan）
# ═══════════════════════════════════════════════════════════
DELIVERY_DIR = "/home/admin/wbtools/backend/uploads/delivery/"


class DeliveryItemIn(BaseModel):
    product_model: str
    quantity: int = 0
    remark: str = ""                        # 尺码备注（每行单独留言）
    box_item_id: Optional[int] = None       # 来源箱子库存明细行 id（精确到某一包）
    box_code: str = ""                      # 来源箱唛编码（快照，一个发货箱可来自多个箱唛）


class DeliveryBoxIn(BaseModel):
    box_id: Optional[int] = None
    box_code: str = ""
    outer_code: str = ""        # 外箱编码（用户手工填写）
    filename: str = ""          # 上传后的存储文件名（uuid_原名）
    original_name: str = ""     # 原始文件名
    items: list[DeliveryItemIn] = []


class DeliveryPlanCreateRequest(BaseModel):
    plan_date: str = ""
    station: str = ""           # 仓库 / 站点
    remark: str = ""
    boxes: list[DeliveryBoxIn] = []


def _safe_delivery_path(filename: str) -> str:
    """把存储文件名解析成 DELIVERY_DIR 下的绝对路径，防止路径穿越。"""
    base = os.path.basename(filename or "")
    return os.path.join(DELIVERY_DIR, base)


def _delivery_plan_dict(p: DeliveryPlan, boxes: list, items_by_box: dict, files: list = None) -> dict:
    out_boxes = []
    total_qty = 0
    for b in boxes:
        its = items_by_box.get(b.id, [])
        q = sum(int(i.quantity or 0) for i in its)
        total_qty += q
        out_boxes.append({
            "id": b.id,
            "box_id": b.box_id,
            "box_code": b.box_code or "",
            "outer_code": getattr(b, "outer_code", "") or "",
            "filename": b.filename or "",
            "original_name": b.original_name if hasattr(b, "original_name") else (b.filename or ""),
            "has_file": bool(b.filename),
            "items": [{"id": i.id, "product_model": i.product_model or "", "quantity": i.quantity or 0,
                       "remark": getattr(i, "remark", "") or "",
                       "box_item_id": getattr(i, "box_item_id", None), "box_code": getattr(i, "box_code", "") or ""} for i in its],
            "total_qty": q,
        })
    return {
        "id": p.id,
        "plan_date": p.plan_date or "",
        "station": p.station or "",
        "remark": p.remark or "",
        "status": p.status or "待出库",
        "box_count": len(boxes),
        "total_qty": total_qty,
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "completed_at": p.completed_at.isoformat() if p.completed_at else None,
        "files": [{"id": f.id, "filename": f.filename or "", "original_name": f.original_name or f.filename or ""}
                  for f in (files or [])],
        "boxes": out_boxes,
    }


async def _load_plan_files(db: AsyncSession, plan_id: int):
    r = await db.execute(select(DeliveryPlanFile).where(DeliveryPlanFile.plan_id == plan_id).order_by(DeliveryPlanFile.id))
    return r.scalars().all()


async def _load_plan_boxes(db: AsyncSession, plan_id: int):
    r = await db.execute(select(DeliveryPlanBox).where(DeliveryPlanBox.plan_id == plan_id).order_by(DeliveryPlanBox.id))
    boxes = r.scalars().all()
    ids = [b.id for b in boxes]
    items_by_box = {}
    if ids:
        ri = await db.execute(select(DeliveryPlanItem).where(DeliveryPlanItem.plan_box_id.in_(ids)).order_by(DeliveryPlanItem.id))
        for it in ri.scalars().all():
            items_by_box.setdefault(it.plan_box_id, []).append(it)
    return boxes, items_by_box


@router.post("/delivery/upload-file")
async def delivery_upload_file(
    file: UploadFile = File(...),
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
):
    """上传箱子附属文件（创建计划前先传，拿到存储文件名）。"""
    os.makedirs(DELIVERY_DIR, exist_ok=True)
    orig = file.filename or "file"
    stored = f"{uuid.uuid4()}_{orig}"
    content = await file.read()
    with open(_safe_delivery_path(stored), "wb") as f:
        f.write(content)
    return {"status": "success", "filename": stored, "original_name": orig}


@router.post("/delivery/plans/{pid}/files")
async def delivery_upload_plan_files(
    pid: int,
    files: list[UploadFile] = File(...),
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """给送仓计划上传送仓文件（支持一次多个）。"""
    p = await db.get(DeliveryPlan, pid)
    if not p or p.store_id != store_id:
        raise HTTPException(status_code=404, detail="送仓计划不存在")
    os.makedirs(DELIVERY_DIR, exist_ok=True)
    saved = []
    for file in files:
        if not file or not (file.filename or "").strip():
            continue
        orig = file.filename.strip()
        stored = f"{uuid.uuid4()}_{orig}"
        content = await file.read()
        with open(_safe_delivery_path(stored), "wb") as f:
            f.write(content)
        rec = DeliveryPlanFile(plan_id=pid, filename=stored, original_name=orig)
        db.add(rec)
        await db.flush()
        saved.append({"id": rec.id, "filename": stored, "original_name": orig})
    await db.commit()
    return {"status": "success", "files": saved}


@router.get("/delivery/plans/{pid}/files/{fid}/download")
async def delivery_download_plan_file(
    pid: int,
    fid: int,
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """下载送仓计划的某个送仓文件。"""
    p = await db.get(DeliveryPlan, pid)
    if not p or p.store_id != store_id:
        raise HTTPException(status_code=404, detail="送仓计划不存在")
    rec = await db.get(DeliveryPlanFile, fid)
    if not rec or rec.plan_id != pid:
        raise HTTPException(status_code=404, detail="文件不存在")
    fp = _safe_delivery_path(rec.filename or "")
    if not os.path.exists(fp):
        raise HTTPException(status_code=404, detail="文件已丢失")
    dl_name = rec.original_name or rec.filename or "file"
    return FileResponse(fp, filename=dl_name,
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(dl_name)}"})


@router.post("/delivery/plans/{pid}/files/{fid}/delete")
async def delivery_delete_plan_file(
    pid: int,
    fid: int,
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """删除送仓计划里的单个送仓文件（仅未完成可删）：删记录 + 物理文件，便于传错后重传。"""
    p = await db.get(DeliveryPlan, pid)
    if not p or p.store_id != store_id:
        raise HTTPException(status_code=404, detail="送仓计划不存在")
    if (p.status or "") == "已完成":
        raise HTTPException(status_code=400, detail="已完成送仓的计划不可修改")
    rec = await db.get(DeliveryPlanFile, fid)
    if not rec or rec.plan_id != pid:
        raise HTTPException(status_code=404, detail="文件不存在")
    fn = rec.filename or ""
    await db.delete(rec)
    await db.commit()
    if fn:
        fp = _safe_delivery_path(fn)
        if os.path.exists(fp):
            try:
                os.remove(fp)
            except Exception:
                pass
    return {"status": "success"}


@router.get("/delivery/plans")
async def delivery_list_plans(
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """送仓计划列表（按创建时间倒序）。"""
    r = await db.execute(select(DeliveryPlan).where(DeliveryPlan.store_id == store_id).order_by(DeliveryPlan.id.desc()))
    plans = r.scalars().all()
    result = []
    for p in plans:
        boxes, items_by_box = await _load_plan_boxes(db, p.id)
        files = await _load_plan_files(db, p.id)
        result.append(_delivery_plan_dict(p, boxes, items_by_box, files))
    return {"plans": result}


@router.get("/delivery/plans/{pid}")
async def delivery_get_plan(
    pid: int,
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """单个送仓计划详情（含箱子与明细）。"""
    p = await db.get(DeliveryPlan, pid)
    if not p or p.store_id != store_id:
        raise HTTPException(status_code=404, detail="送仓计划不存在")
    boxes, items_by_box = await _load_plan_boxes(db, pid)
    files = await _load_plan_files(db, pid)
    return {"status": "success", "plan": _delivery_plan_dict(p, boxes, items_by_box, files)}


@router.post("/delivery/plans")
async def delivery_create_plan(
    req: DeliveryPlanCreateRequest,
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """创建送仓计划：含送仓时间、站点、备注与多个箱子（各带型号数量 + 附属文件）。"""
    if not (req.station or "").strip():
        raise HTTPException(status_code=400, detail="请选择送仓站点")
    boxes = [b for b in req.boxes if (b.items and any(int(i.quantity or 0) > 0 for i in b.items))]
    if not boxes:
        raise HTTPException(status_code=400, detail="请至少填写一个箱子的产品型号与数量")
    if any(not (b.outer_code or "").strip() for b in boxes):
        raise HTTPException(status_code=400, detail="请填写每个箱子的外箱编码")

    plan = DeliveryPlan(
        store_id=store_id,
        plan_date=(req.plan_date or "").strip(),
        station=(req.station or "").strip(),
        remark=(req.remark or "").strip(),
        status="待出库",
    )
    db.add(plan)
    await db.flush()   # 拿到 plan.id

    for b in boxes:
        code = (b.box_code or "").strip()
        if not code:
            code = "、".join(sorted({(it.box_code or "").strip() for it in b.items if (it.box_code or "").strip()}))
        pb = DeliveryPlanBox(
            plan_id=plan.id,
            box_id=b.box_id,
            box_code=code,
            outer_code=(b.outer_code or "").strip(),
            filename=(b.filename or "").strip(),
            original_name=(b.original_name or "").strip(),
        )
        db.add(pb)
        await db.flush()
        for it in b.items:
            q = int(it.quantity or 0)
            if q <= 0:
                continue
            db.add(DeliveryPlanItem(plan_box_id=pb.id, product_model=(it.product_model or "").strip(), quantity=q,
                                    remark=(it.remark or "").strip(),
                                    box_item_id=it.box_item_id, box_code=(it.box_code or "").strip()))
    await db.commit()
    return {"status": "success", "id": plan.id}


@router.post("/delivery/plans/{pid}/update")
async def delivery_update_plan(
    pid: int,
    req: DeliveryPlanCreateRequest,
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """编辑送仓计划（仅未完成时可编辑）：整份覆盖。旧的附属文件若被更换则删除。"""
    p = await db.get(DeliveryPlan, pid)
    if not p or p.store_id != store_id:
        raise HTTPException(status_code=404, detail="送仓计划不存在")
    if (p.status or "") == "已完成":
        raise HTTPException(status_code=400, detail="已完成送仓的计划不可编辑")
    if not (req.station or "").strip():
        raise HTTPException(status_code=400, detail="请选择送仓站点")
    boxes_in = [b for b in req.boxes if (b.items and any(int(i.quantity or 0) > 0 for i in b.items))]
    if not boxes_in:
        raise HTTPException(status_code=400, detail="请至少填写一个箱子的产品型号与数量")
    if any(not (b.outer_code or "").strip() for b in boxes_in):
        raise HTTPException(status_code=400, detail="请填写每个箱子的外箱编码")

    p.plan_date = (req.plan_date or "").strip()
    p.station = (req.station or "").strip()
    p.remark = (req.remark or "").strip()

    # 收集旧文件，便于替换后清理
    old_boxes, _ = await _load_plan_boxes(db, pid)
    old_files = {(ob.filename or "") for ob in old_boxes if ob.filename}
    # 删除旧箱子与明细
    old_ids = [ob.id for ob in old_boxes]
    if old_ids:
        await db.execute(delete(DeliveryPlanItem).where(DeliveryPlanItem.plan_box_id.in_(old_ids)))
        await db.execute(delete(DeliveryPlanBox).where(DeliveryPlanBox.id.in_(old_ids)))

    new_files = set()
    for b in boxes_in:
        _code = (b.box_code or "").strip()
        if not _code:
            _code = "、".join(sorted({(it.box_code or "").strip() for it in b.items if (it.box_code or "").strip()}))
        pb = DeliveryPlanBox(
            plan_id=pid,
            box_id=b.box_id,
            box_code=_code,
            outer_code=(b.outer_code or "").strip(),
            filename=(b.filename or "").strip(),
            original_name=(b.original_name or "").strip(),
        )
        db.add(pb)
        await db.flush()
        if pb.filename:
            new_files.add(pb.filename)
        for it in b.items:
            q = int(it.quantity or 0)
            if q <= 0:
                continue
            db.add(DeliveryPlanItem(plan_box_id=pb.id, product_model=(it.product_model or "").strip(), quantity=q,
                                    remark=(it.remark or "").strip(),
                                    box_item_id=it.box_item_id, box_code=(it.box_code or "").strip()))
    await db.commit()

    # 清理被替换掉、不再引用的旧文件
    for fn in (old_files - new_files):
        fp = _safe_delivery_path(fn)
        if os.path.exists(fp):
            try:
                os.remove(fp)
            except Exception:
                pass
    return {"status": "success", "id": pid}


@router.post("/delivery/plans/{pid}/outbound")
async def delivery_outbound(
    pid: int,
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """确认出库：校验箱子库存是否充足，充足则扣减对应数量并把计划置为「已完成」。"""
    p = await db.get(DeliveryPlan, pid)
    if not p or p.store_id != store_id:
        raise HTTPException(status_code=404, detail="送仓计划不存在")
    if (p.status or "") == "已完成":
        raise HTTPException(status_code=400, detail="该计划已出库完成")

    boxes, items_by_box = await _load_plan_boxes(db, pid)
    if not boxes:
        raise HTTPException(status_code=400, detail="计划中没有箱子，无法出库")

    # 一个发货箱可来自多个来源箱唛，明细按 box_item_id 精确扣减（跨不同来源箱）
    _bi_cache = {}      # box_item_id -> BoxItem 对象（本店铺校验）
    _remaining = {}     # box_item_id -> 剩余数量（工作副本，校验通过后再落）

    async def _get_bi(bid):
        if bid not in _bi_cache:
            rr = await db.execute(
                select(BoxItem).join(Box, Box.id == BoxItem.box_id)
                .where(BoxItem.id == bid, Box.store_id == store_id)
            )
            _bi_cache[bid] = rr.scalar_one_or_none()
        return _bi_cache[bid]

    def _cur(bi):
        if bi.id not in _remaining:
            _remaining[bi.id] = int(bi.quantity or 0)
        return _remaining[bi.id]

    async def _fallback_matches(b, it):
        """旧数据无 box_item_id 时：按「来源箱唛 + 型号」定位库存行聚合。"""
        src_code = ((getattr(it, "box_code", None) or b.box_code) or "").strip()
        if not src_code:
            return []
        rb = await db.execute(select(Box).where(Box.store_id == store_id, Box.box_code == src_code))
        box_obj = rb.scalar_one_or_none()
        if not box_obj:
            return []
        rbi = await db.execute(
            select(BoxItem).where(BoxItem.box_id == box_obj.id, BoxItem.product_model == (it.product_model or "")).order_by(BoxItem.id)
        )
        out = rbi.scalars().all()
        for m in out:
            _bi_cache[m.id] = m
        return out

    # 第一遍：校验库存充足
    shortages = []
    for b in boxes:
        for it in items_by_box.get(b.id, []):
            q = int(it.quantity or 0)
            if q <= 0:
                continue
            model = it.product_model or ""
            bid = getattr(it, "box_item_id", None)
            bi = await _get_bi(bid) if bid else None
            # 候选库存行：优先「计划指定的那一包」；它不够（或已用完为 0）时，
            # 自动改扣同一来源箱内同型号的其他包（箱内拆包场景）。
            candidates = []
            if bi is not None and (bi.product_model or "") == model:
                candidates.append(bi)
                rsib = await db.execute(
                    select(BoxItem).where(
                        BoxItem.box_id == bi.box_id,
                        BoxItem.product_model == model,
                        BoxItem.id != bi.id,
                    ).order_by(BoxItem.id)
                )
                for sib in rsib.scalars().all():
                    _bi_cache.setdefault(sib.id, sib)
                    candidates.append(sib)
            if not candidates:
                candidates = await _fallback_matches(b, it)

            total_cur = sum(_cur(c) for c in candidates)
            if total_cur < q:
                shortages.append({"box_code": getattr(it, "box_code", None) or b.box_code or "",
                                  "product_model": model, "available": total_cur, "requested": q})
            else:
                # 有库存的先扣（FIFO：指定包 → 同箱其他包）
                need = q
                for c in candidates:
                    if need <= 0:
                        break
                    cur = _cur(c)
                    take = min(cur, need)
                    if take > 0:
                        _remaining[c.id] = cur - take
                        need -= take

    if shortages:
        detail_lines = [
            f"{s['box_code']} / {s['product_model']}：库存 {s['available']}，需出库 {s['requested']}"
            for s in shortages
        ]
        return JSONResponse(status_code=400, content={
            "status": "insufficient",
            "detail": "库存不足，请重新填写数量：" + "；".join(detail_lines),
            "shortages": shortages,
        })

    # 第二遍：落扣减 + 记录箱子库存变化日志（action=outbound，送仓出库）
    now_local = datetime.now()
    out_details = []   # (box_item, delta>0, remaining)
    for bid_, rem in _remaining.items():
        bi = _bi_cache[bid_]
        old = int(bi.quantity or 0)
        delta = old - rem
        bi.quantity = rem
        if delta > 0:
            out_details.append((bi, delta, rem))
    # 批量取箱唛快照（箱内型号出库后剩余一并入日志）
    _box_ids = {bi.box_id for bi, _, _ in out_details if bi.box_id}
    box_code_map = {}
    if _box_ids:
        rb = await db.execute(select(Box.id, Box.box_code).where(Box.id.in_(_box_ids), Box.store_id == store_id))
        box_code_map = {rid: (rcode or "") for rid, rcode in rb.all()}
    for bi, delta, rem in out_details:
        bcode = box_code_map.get(bi.box_id, "")
        db.add(InventoryLog(
            store_id=store_id,
            code=bcode,
            product_name=bi.product_model or "",
            action="outbound",
            delta=-delta,
            quantity_after=rem,
            defect_after=0,
            box_id=bi.box_id,
            box_code=bcode,
            log_date=now_local.strftime("%Y-%m-%d"),
            created_at=now_local,
        ))
    p.status = "已完成"
    p.completed_at = datetime.utcnow()
    await db.commit()
    return {"status": "success", "id": pid}


@router.post("/delivery/plans/{pid}/delete")
async def delivery_delete_plan(
    pid: int,
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """删除送仓计划（仅未完成时可删除）：连带删除箱子、明细与附属文件。"""
    p = await db.get(DeliveryPlan, pid)
    if not p or p.store_id != store_id:
        raise HTTPException(status_code=404, detail="送仓计划不存在")
    if (p.status or "") == "已完成":
        raise HTTPException(status_code=400, detail="已完成送仓的计划不可删除")

    boxes, _ = await _load_plan_boxes(db, pid)
    files = [b.filename for b in boxes if b.filename]
    ids = [b.id for b in boxes]
    if ids:
        await db.execute(delete(DeliveryPlanItem).where(DeliveryPlanItem.plan_box_id.in_(ids)))
        await db.execute(delete(DeliveryPlanBox).where(DeliveryPlanBox.id.in_(ids)))
    # 送仓文件：连带删除记录与磁盘文件
    pfiles = await _load_plan_files(db, pid)
    files.extend([f.filename for f in pfiles if f.filename])
    await db.execute(delete(DeliveryPlanFile).where(DeliveryPlanFile.plan_id == pid))
    await db.delete(p)
    await db.commit()
    for fn in files:
        fp = _safe_delivery_path(fn)
        if os.path.exists(fp):
            try:
                os.remove(fp)
            except Exception:
                pass
    return {"status": "success"}


@router.get("/delivery/plans/{pid}/boxes/{pbid}/download")
async def delivery_download_file(
    pid: int,
    pbid: int,
    store_id: int = Query(1),
    username: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """下载送仓计划某箱子的附属文件。"""
    p = await db.get(DeliveryPlan, pid)
    if not p or p.store_id != store_id:
        raise HTTPException(status_code=404, detail="送仓计划不存在")
    b = await db.get(DeliveryPlanBox, pbid)
    if not b or b.plan_id != pid:
        raise HTTPException(status_code=404, detail="箱子不存在")
    if not b.filename:
        raise HTTPException(status_code=404, detail="该箱子没有上传文件")
    fp = _safe_delivery_path(b.filename)
    if not os.path.exists(fp):
        raise HTTPException(status_code=404, detail="文件已不存在")
    return FileResponse(fp, filename=b.original_name or b.filename)
