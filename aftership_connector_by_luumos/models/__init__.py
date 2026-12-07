# -*- coding: utf-8 -*-
from . import delivery_carrier
from . import res_config_settings
from . import stock_picking
# Checkpoint chatter + delivery-exception tasks. Second
# stock.picking class — must load after stock_picking, whose module-level
# AFTERSHIP_STATUS_LABELS it imports.
from . import stock_picking_checkpoint
from . import res_partner
from . import luumos_aftership_alert_config
# Abstract mixin — must load before the queue-line models mix it in.
from . import luumos_aftership_queue_retry_mixin
from . import luumos_aftership_log
from . import luumos_aftership_execution_log
from . import luumos_aftership_connector
# Extends luumos.aftership.connector — must load after it.
from . import luumos_aftership_cron_health
from . import luumos_aftership_product_data_queue
from . import luumos_aftership_stock_data_queue
from . import luumos_aftership_order_data_queue
from . import luumos_aftership_order_line
from . import luumos_aftership_delivery_data_queue
from . import product_product
from . import stock_quant
from . import sale_order
from . import luumos_aftership_return
from . import luumos_aftership_return_rule
from . import luumos_aftership_return_data_queue
from . import luumos_aftership_tracking_data_queue
from . import luumos_aftership_return_wizard
from . import luumos_aftership_return_reason
# Guards the manual refund buttons and the close queue
# against exchange credit notes. Loads after luumos_aftership_return, which defines
# stock.picking.luumos_aftership_is_exchange, and after sale_order/luumos_aftership_order_line.
from . import account_move
from . import stock_move
