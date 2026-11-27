"""Multi-Broker integration architecture supporting Angel One, Zerodha Kite, and Motilal Oswal."""
from app.broker.base import (
    BrokerAdapter,
    BrokerAuthResult,
    BrokerConnectionStatus,
    BrokerFunds,
    BrokerInstrument,
    BrokerOrderModifyRequest,
    BrokerOrderRequest,
    BrokerOrderResponse,
    BrokerPosition,
    BrokerProfile,
    BrokerTrade,
    BrokerType,
    ExecutionMode,
    OrderProduct,
    OrderSide,
    OrderStatus,
    OrderType,
)
from app.broker.angel_one import AngelOneAdapter
from app.broker.zerodha import ZerodhaKiteAdapter
from app.broker.motilal_oswal import MotilalOswalAdapter
from app.broker.registry import MultiBrokerRegistry, multi_broker_registry

__all__ = [
    "BrokerAdapter",
    "BrokerAuthResult",
    "BrokerConnectionStatus",
    "BrokerFunds",
    "BrokerInstrument",
    "BrokerOrderModifyRequest",
    "BrokerOrderRequest",
    "BrokerOrderResponse",
    "BrokerPosition",
    "BrokerProfile",
    "BrokerTrade",
    "BrokerType",
    "ExecutionMode",
    "OrderProduct",
    "OrderSide",
    "OrderStatus",
    "OrderType",
    "AngelOneAdapter",
    "ZerodhaKiteAdapter",
    "MotilalOswalAdapter",
    "MultiBrokerRegistry",
    "multi_broker_registry",
]
