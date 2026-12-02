from sqlalchemy import Column, ForeignKey, Integer, UniqueConstraint
from sqlalchemy.orm import relationship

from app.core.database import Base


class StoreCustomerTier(Base):
    """Customer Chart: an extra tier a location is ALSO in, besides its home
    tier (Store.customer_tier_id) -- e.g. 2MKL BEVERAGES under Coca Cola T2
    and also under 2MKL's own tier. The tier picked on Trip Dispatch decides
    which one a trip is for (app/services/customer_tiers.py plan_trip)."""

    __tablename__ = "tpc_store_customer_tiers"
    __table_args__ = (UniqueConstraint("store_id", "customer_tier_id", name="uq_store_customer_tier"),)

    id = Column(Integer, primary_key=True, index=True)
    store_id = Column(Integer, ForeignKey("tpc_stores.id", ondelete="CASCADE"), nullable=False, index=True)
    customer_tier_id = Column(
        Integer, ForeignKey("tpc_customer_tiers.id", ondelete="CASCADE"), nullable=False, index=True
    )

    customer_tier = relationship("CustomerTier", lazy="joined")
