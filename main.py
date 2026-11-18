from fastapi import FastAPI, Depends, HTTPException, Query, Header
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session
from sqlalchemy import func, inspect, text
from datetime import datetime, timedelta
import os
import secrets
import models, schemas, auth, seed
from database import engine

BOOKING_FEE_KZT = int(os.getenv("BOOKING_FEE_KZT", "100"))
KASPI_PHONE = os.getenv("KASPI_PHONE", "+77471237155")
WHATSAPP_PHONE = os.getenv("WHATSAPP_PHONE", "+77055104531")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "qadam2025")

models.Base.metadata.create_all(bind=engine)

app = FastAPI(title="Qadam Food API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def startup():
    db = auth.SessionLocal()
    try:
        if "owner_user_id" not in {column["name"] for column in inspect(engine).get_columns("stores")}:
            with engine.begin() as connection:
                connection.execute(text("ALTER TABLE stores ADD COLUMN owner_user_id INTEGER"))
        if "is_active" not in {column["name"] for column in inspect(engine).get_columns("stores")}:
            with engine.begin() as connection:
                connection.execute(text("ALTER TABLE stores ADD COLUMN is_active BOOLEAN NOT NULL DEFAULT TRUE"))
        if engine.dialect.name == "postgresql":
            with engine.begin() as connection:
                connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS request_key VARCHAR"))
                connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS paid_at TIMESTAMP"))
                connection.execute(text("ALTER TABLE orders ADD COLUMN IF NOT EXISTS pickup_code VARCHAR"))
                connection.execute(text("ALTER TABLE orders ALTER COLUMN status SET DEFAULT 'pending'"))
        else:
            order_columns = {column["name"] for column in inspect(engine).get_columns("orders")}
            with engine.begin() as connection:
                if "request_key" not in order_columns:
                    connection.execute(text("ALTER TABLE orders ADD COLUMN request_key VARCHAR"))
                if "paid_at" not in order_columns:
                    connection.execute(text("ALTER TABLE orders ADD COLUMN paid_at TIMESTAMP"))
                if "pickup_code" not in order_columns:
                    connection.execute(text("ALTER TABLE orders ADD COLUMN pickup_code VARCHAR"))
        if engine.dialect.name == "postgresql":
            with engine.begin() as connection:
                connection.execute(text("ALTER TABLE orders ALTER COLUMN qr_code DROP NOT NULL"))
        with engine.begin() as connection:
            connection.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_orders_request_key ON orders (request_key)"
            ))
            connection.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_orders_pickup_code ON orders (pickup_code)"
            ))
        seed.seed_if_empty(db)
    finally:
        db.close()


def serialize_bag(b: models.Bag):
    return {
        "id": b.id,
        "title": b.title,
        "description": b.description,
        "original_price": b.original_price,
        "discounted_price": b.discounted_price,
        "pickup_start": b.pickup_start,
        "pickup_end": b.pickup_end,
        "pickup_date": "today",
        "quantity_available": b.quantity_available,
        "image_url": b.image_url,
        "status": b.status,
        "store_id": b.store_id,
        "stores": {
            "id": b.store.id if b.store else None,
            "name": b.store.name if b.store else "Store",
            "rating": b.store.rating if b.store else 4.5,
            "address": b.store.address if b.store else "",
            "category": b.store.category if b.store else "Кафе",
            "image_url": b.store.image_url if b.store else None,
            "working_hours": b.store.working_hours if b.store else "",
        },
    }


def serialize_order(o: models.Order):
    return {
        "id": o.id,
        "booking_number": f"QF-{o.id}",
        "qr_code": None if (o.qr_code or "").startswith("RESERVATION-") else o.qr_code,
        "status": o.status,
        "created_at": o.created_at,
        "paid_at": o.paid_at,
        "pickup_code": o.pickup_code if o.status == "paid" else None,
        "user_id": o.user_id,
        "bag_id": o.bag_id,
        "bags": {
            "title": o.bag.title if o.bag else "Surprise Bag",
            "pickup_start": o.bag.pickup_start if o.bag else "",
            "pickup_end": o.bag.pickup_end if o.bag else "",
            "discounted_price": o.bag.discounted_price if o.bag else 0,
            "original_price": o.bag.original_price if o.bag else 0,
            "stores": {"name": o.bag.store.name if o.bag and o.bag.store else "Store"},
        },
        "user": {
            "full_name": o.user.full_name if o.user else "",
            "email": o.user.email if o.user else "",
        },
    }


def require_admin(x_admin_password: str = Header(default="", alias="X-Admin-Password")):
    if not secrets.compare_digest(x_admin_password, ADMIN_PASSWORD):
        raise HTTPException(status_code=403, detail="Әкімші құпиясөзі қате")


def booking_payment_details():
    return {
        "booking_fee": BOOKING_FEE_KZT,
        "kaspi_phone": KASPI_PHONE,
        "whatsapp_phone": WHATSAPP_PHONE,
    }


def expire_stale_bookings(db: Session):
    cutoff = datetime.utcnow() - timedelta(minutes=15)
    stale_orders = (
        db.query(models.Order)
        .filter(models.Order.status == "pending", models.Order.created_at <= cutoff)
        .with_for_update()
        .all()
    )
    for order in stale_orders:
        order.status = "cancelled"
        bag = db.query(models.Bag).filter(models.Bag.id == order.bag_id).first()
        if bag:
            bag.quantity_available = (bag.quantity_available or 0) + 1
            if bag.status == "sold_out":
                bag.status = "active"
    if stale_orders:
        db.commit()
    return len(stale_orders)


@app.get("/")
def root():
    return {"status": "ok", "app": "Qadam Food API"}


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/config/booking")
def get_booking_config():
    return booking_payment_details()


@app.post("/api/register", response_model=schemas.Token)
def register(user: schemas.UserCreate, db: Session = Depends(auth.get_db)):
    try:
        db_user = db.query(models.User).filter(models.User.email == user.email).first()
        if db_user:
            raise HTTPException(status_code=400, detail="Бұл email тіркелген")

        hashed_pwd = auth.get_password_hash(user.password)
        new_user = models.User(
            email=user.email,
            hashed_password=hashed_pwd,
            full_name=user.full_name,
        )
        db.add(new_user)
        db.commit()
        db.refresh(new_user)

        token = auth.create_access_token(data={"sub": new_user.email})
        return {"access_token": token, "token_type": "bearer"}
    except HTTPException:
        raise
    except Exception as e:
        import traceback
        print("🔥 SERVER ERROR:", e)
        print(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/login", response_model=schemas.Token)
def login(user: schemas.UserLogin, db: Session = Depends(auth.get_db)):
    db_user = db.query(models.User).filter(models.User.email == user.email).first()
    if not db_user or not auth.verify_password(user.password, db_user.hashed_password):
        raise HTTPException(status_code=401, detail="Email немесе құпиясөз қате")

    token = auth.create_access_token(data={"sub": db_user.email})
    return {"access_token": token, "token_type": "bearer"}


@app.get("/api/me")
def get_me(current_user: models.User = Depends(auth.get_current_user)):
    return {
        "id": current_user.id,
        "email": current_user.email,
        "full_name": current_user.full_name,
        "points": current_user.points,
        "role": current_user.role,
        "merchant_store_ids": [store.id for store in current_user.merchant_stores],
    }


@app.get("/api/stores")
def get_stores(db: Session = Depends(auth.get_db)):
    return db.query(models.Store).filter(models.Store.is_active.is_(True)).all()


@app.get("/api/stores/{store_id}")
def get_store(store_id: int, db: Session = Depends(auth.get_db)):
    store = db.query(models.Store).filter(models.Store.id == store_id, models.Store.is_active.is_(True)).first()
    if not store:
        raise HTTPException(status_code=404, detail="Кафе табылмады")
    bags = db.query(models.Bag).filter(models.Bag.store_id == store_id, models.Bag.status == "active").all()
    return {
        "id": store.id,
        "name": store.name,
        "address": store.address,
        "phone": store.phone,
        "working_hours": store.working_hours,
        "category": store.category,
        "rating": store.rating,
        "image_url": store.image_url,
        "bags": [serialize_bag(b) for b in bags],
    }


@app.get("/api/stores/{store_id}/announcements")
def get_store_announcements(store_id: int, db: Session = Depends(auth.get_db)):
    return db.query(models.Announcement).join(models.Store).filter(
        models.Announcement.store_id == store_id,
        models.Store.is_active.is_(True),
    ).order_by(models.Announcement.created_at.desc()).all()


@app.get("/api/announcements")
def get_announcements(db: Session = Depends(auth.get_db)):
    rows = (db.query(models.Announcement)
        .join(models.Store, models.Store.id == models.Announcement.store_id)
        .filter(models.Store.is_active.is_(True))
        .order_by(models.Announcement.created_at.desc()).limit(12).all())
    return [{"id": row.id, "store_id": row.store_id, "store_name": row.store.name,
             "title": row.title, "body": row.body, "created_at": row.created_at} for row in rows]


@app.get("/api/merchant/stores/{store_id}")
def get_merchant_store(
    store_id: int,
    db: Session = Depends(auth.get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    store = db.query(models.Store).filter(models.Store.id == store_id, models.Store.is_active.is_(True)).first()
    if not store:
        raise HTTPException(status_code=404, detail="Кафе табылмады")
    if current_user.role != "merchant" or store.owner_user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Бұл кафе кабинетіне рұқсат жоқ")
    return {"id": store.id, "name": store.name, "address": store.address, "image_url": store.image_url}


@app.post("/api/merchant/stores/{store_id}/announcements")
def create_announcement(
    store_id: int,
    announcement: schemas.AnnouncementCreate,
    db: Session = Depends(auth.get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    store = db.query(models.Store).filter(models.Store.id == store_id, models.Store.is_active.is_(True)).first()
    if not store:
        raise HTTPException(status_code=404, detail="Кафе табылмады")
    if current_user.role != "merchant" or store.owner_user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Бұл кафе кабинетіне рұқсат жоқ")
    title = announcement.title.strip()
    body = announcement.body.strip()
    if not title or not body:
        raise HTTPException(status_code=422, detail="Тақырып пен мәтінді толтырыңыз")
    item = models.Announcement(store_id=store_id, title=title, body=body)
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


@app.post("/api/stores")
def create_store(store: schemas.StoreCreate, db: Session = Depends(auth.get_db)):
    new_store = models.Store(**store.dict())
    db.add(new_store)
    db.commit()
    db.refresh(new_store)
    return new_store


@app.get("/api/bags")
def get_bags(
    q: str = Query(default=""),
    category: str = Query(default=""),
    db: Session = Depends(auth.get_db),
):
    bags = (db.query(models.Bag).join(models.Store)
        .filter(models.Bag.status == "active", models.Store.is_active.is_(True)).all())
    result = []
    for b in bags:
        item = serialize_bag(b)
        hay = f"{item['title']} {item['stores']['name']} {item['stores']['category']}".lower()
        if q and q.lower() not in hay:
            continue
        if category and item["stores"]["category"] != category:
            continue
        result.append(item)
    return result


@app.post("/api/bags")
def create_bag(bag: schemas.BagCreate, db: Session = Depends(auth.get_db)):
    new_bag = models.Bag(**bag.dict())
    db.add(new_bag)
    db.commit()
    db.refresh(new_bag)
    return new_bag


@app.post("/api/orders/reserve")
def reserve_order(
    order: schemas.OrderCreate,
    db: Session = Depends(auth.get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    expire_stale_bookings(db)
    existing = (
        db.query(models.Order)
        .filter(
            models.Order.user_id == current_user.id,
            models.Order.bag_id == order.bag_id,
            models.Order.status == "pending",
        )
        .order_by(models.Order.created_at.desc())
        .first()
    )
    if existing:
        return {
            "order_id": existing.id,
            "booking_number": f"QF-{existing.id}",
            "status": existing.status,
            **booking_payment_details(),
        }

    bag = (
        db.query(models.Bag)
        .filter(models.Bag.id == order.bag_id)
        .with_for_update()
        .first()
    )
    # Another request from the same customer may have reserved while this
    # request waited for the bag row lock.
    existing = (
        db.query(models.Order)
        .filter(
            models.Order.user_id == current_user.id,
            models.Order.bag_id == order.bag_id,
            models.Order.status == "pending",
        )
        .order_by(models.Order.created_at.desc())
        .first()
    )
    if existing:
        return {
            "order_id": existing.id,
            "booking_number": f"QF-{existing.id}",
            "status": existing.status,
            **booking_payment_details(),
        }
    if not bag or bag.quantity_available <= 0:
        raise HTTPException(status_code=400, detail="Пакет таусылған")

    new_order = models.Order(
        user_id=current_user.id,
        bag_id=bag.id,
        # The old SQLite schema required qr_code; this unique legacy marker
        # keeps upgrades compatible and is never returned to clients as a QR.
        qr_code=f"RESERVATION-{secrets.token_hex(16)}",
        status="pending",
    )

    bag.quantity_available -= 1
    if bag.quantity_available == 0:
        bag.status = "sold_out"

    db.add(new_order)
    db.flush()
    db.commit()
    db.refresh(new_order)

    return {
        "order_id": new_order.id,
        "booking_number": f"QF-{new_order.id}",
        "status": new_order.status,
        **booking_payment_details(),
    }


@app.get("/api/orders/me")
@app.get("/api/orders")
def get_orders(
    db: Session = Depends(auth.get_db),
    current_user: models.User = Depends(auth.get_current_user),
):
    expire_stale_bookings(db)
    orders = (
        db.query(models.Order)
        .filter(models.Order.user_id == current_user.id)
        .order_by(models.Order.created_at.desc())
        .all()
    )
    return [serialize_order(o) for o in orders]


@app.get("/api/admin/orders")
def get_admin_orders(
    status: str = Query(default=""),
    db: Session = Depends(auth.get_db),
    _admin: None = Depends(require_admin),
):
    expire_stale_bookings(db)
    valid_statuses = {"pending", "paid", "completed", "cancelled"}
    if status and status not in valid_statuses:
        raise HTTPException(status_code=422, detail="Тапсырыс күйі дұрыс емес")
    query = db.query(models.Order)
    if status:
        query = query.filter(models.Order.status == status)
    orders = query.order_by(models.Order.created_at.desc()).all()
    return [serialize_order(o) for o in orders]


@app.post("/api/admin/orders/{order_id}/confirm")
def confirm_booking(
    order_id: int,
    db: Session = Depends(auth.get_db),
    _admin: None = Depends(require_admin),
):
    expire_stale_bookings(db)
    order = (
        db.query(models.Order)
        .filter(models.Order.id == order_id)
        .with_for_update()
        .first()
    )
    if not order:
        raise HTTPException(status_code=404, detail="Бронь табылмады")
    if order.status == "paid" and order.pickup_code:
        return {"order_id": order.id, "booking_number": f"QF-{order.id}", "pickup_code": order.pickup_code}
    if order.status != "pending":
        raise HTTPException(status_code=409, detail="Растауға болатын күту броні жоқ")

    for _ in range(20):
        candidate = str(secrets.randbelow(900000) + 100000)
        if not db.query(models.Order.id).filter(models.Order.pickup_code == candidate).first():
            order.pickup_code = candidate
            break
    else:
        raise HTTPException(status_code=503, detail="Бірегей код жасау мүмкін болмады")
    order.status = "paid"
    order.paid_at = datetime.utcnow()
    db.commit()
    return {"order_id": order.id, "booking_number": f"QF-{order.id}", "pickup_code": order.pickup_code}


@app.post("/api/admin/redeem")
def redeem_pickup_code(
    payload: schemas.PickupCodeRedeem,
    db: Session = Depends(auth.get_db),
    _admin: None = Depends(require_admin),
):
    code = payload.code.strip()
    if len(code) != 6 or not code.isdigit():
        raise HTTPException(status_code=422, detail="Код 6 саннан тұруы керек")
    order = (
        db.query(models.Order)
        .filter(models.Order.pickup_code == code)
        .with_for_update()
        .first()
    )
    if not order:
        raise HTTPException(status_code=404, detail="Мұндай алу коды табылмады")
    if order.status != "paid":
        message = "Бұл кодпен тапсырыс бұрын алынған" if order.status == "completed" else "Бұл бронь белсенді емес"
        raise HTTPException(status_code=409, detail=message)
    order.status = "completed"
    db.commit()
    return {"message": "Тапсырыс сәтті берілді", "booking_number": f"QF-{order.id}"}


@app.post("/api/admin/orders/{order_id}/cancel")
def cancel_booking(
    order_id: int,
    db: Session = Depends(auth.get_db),
    _admin: None = Depends(require_admin),
):
    expire_stale_bookings(db)
    order = (
        db.query(models.Order)
        .filter(models.Order.id == order_id)
        .with_for_update()
        .first()
    )
    if not order:
        raise HTTPException(status_code=404, detail="Бронь табылмады")
    if order.status != "pending":
        raise HTTPException(status_code=409, detail="Тек төлемі күтілген броньнан бас тартуға болады")
    order.status = "cancelled"
    bag = db.query(models.Bag).filter(models.Bag.id == order.bag_id).first()
    if bag:
        bag.quantity_available = (bag.quantity_available or 0) + 1
        if bag.status == "sold_out":
            bag.status = "active"
    db.commit()
    return {"message": "Броньнан бас тартылды", "booking_number": f"QF-{order.id}"}


@app.delete("/api/stores/{store_id}")
def delete_store(store_id: int, db: Session = Depends(auth.get_db)):
    store = db.query(models.Store).filter(models.Store.id == store_id).first()
    if not store:
        return {"message": "Store not found"}
    bags = db.query(models.Bag).filter(models.Bag.store_id == store_id).all()
    bag_ids = [b.id for b in bags]
    if bag_ids:
        db.query(models.Order).filter(models.Order.bag_id.in_(bag_ids)).delete(synchronize_session=False)
        db.query(models.Bag).filter(models.Bag.store_id == store_id).delete(synchronize_session=False)
    db.delete(store)
    db.commit()
    return {"message": "Store deleted"}


@app.delete("/api/bags/{bag_id}")
def delete_bag(bag_id: int, db: Session = Depends(auth.get_db)):
    bag = db.query(models.Bag).filter(models.Bag.id == bag_id).first()
    if bag:
        db.query(models.Order).filter(models.Order.bag_id == bag_id).delete(synchronize_session=False)
        db.delete(bag)
        db.commit()
    return {"message": "Bag deleted"}


@app.get("/api/users")
def get_all_users(db: Session = Depends(auth.get_db)):
    users = db.query(models.User).order_by(models.User.created_at.desc()).all()
    return [
        {
            "id": u.id,
            "email": u.email,
            "full_name": u.full_name,
            "points": u.points,
            "created_at": u.created_at,
        }
        for u in users
    ]


@app.get("/api/stats")
def get_stats(db: Session = Depends(auth.get_db)):
    users_count = db.query(func.count(models.User.id)).scalar() or 0
    orders_count = db.query(func.count(models.Order.id)).scalar() or 0
    bags_count = db.query(func.count(models.Bag.id)).filter(models.Bag.status == "active").scalar() or 0
    stores_count = db.query(func.count(models.Store.id)).filter(models.Store.is_active.is_(True)).scalar() or 0
    meals_saved = max(orders_count, 12)
    kg_saved = round(meals_saved * 0.4, 1)
    co2 = round(kg_saved * 2.1, 1)
    return {
        "users": users_count,
        "orders": orders_count,
        "active_bags": bags_count,
        "stores": stores_count,
        "meals_saved": meals_saved,
        "kg_saved": kg_saved,
        "co2_prevented": co2,
    }
