package com.simpleerp.mobile.data

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

/**
 * 服务端 `/m/api/` 下各接口的响应模型。
 *
 * 设计原则（与 `app/erp/routes/mobile_api.py` 一一对应）：
 *
 * 1. **金额有两份字段**：`*Cents` 用于排序/正负判断，`*Text` 是服务端已经排好版的
 *    显示字符串。客户端**永不自己格式化金额** —— 千分位、负号位置、小数位这些
 *    规则在 Python 的 `mobile_format.py` 里，照抄一份到这里就等着分叉。
 * 2. 所有字段给默认值：服务端加字段不会让旧版客户端崩，缺字段也不会。
 * 3. `schema` 版本号参与缓存键，字段大改时旧缓存自动失效。
 */

const val API_SCHEMA = 1

@Serializable
data class Envelope(
    val schema: Int = API_SCHEMA,
    val ok: Boolean = false,
    val error: String = "",
    @SerialName("needs_pairing") val needsPairing: Boolean = false,
    @SerialName("lock_seconds") val lockSeconds: Int = 0,
    val paired: Boolean = false,
)

// ---------------------------------------------------------------------------
// 今日概览
// ---------------------------------------------------------------------------

@Serializable
data class TodayOverview(
    val date: String = "",
    @SerialName("date_label") val dateLabel: String = "",
    val weekday: String = "",
    @SerialName("document_count") val documentCount: Int = 0,
    val types: List<TodayType> = emptyList(),
    @SerialName("net_sale_cents") val netSaleCents: Long = 0,
    @SerialName("net_sale_text") val netSaleText: String = "",
    @SerialName("net_purchase_cents") val netPurchaseCents: Long = 0,
    @SerialName("net_purchase_text") val netPurchaseText: String = "",
    val events: List<TodayEvent> = emptyList(),
)

@Serializable
data class TodayType(
    val type: String = "",
    val label: String = "",
    val count: Int = 0,
    @SerialName("amount_cents") val amountCents: Long = 0,
    @SerialName("amount_text") val amountText: String = "",
)

@Serializable
data class TodayEvent(
    @SerialName("order_type") val orderType: String = "",
    @SerialName("type_label") val typeLabel: String = "",
    @SerialName("order_no") val orderNo: String = "",
    @SerialName("customer_name") val customerName: String = "",
    @SerialName("amount_cents") val amountCents: Long = 0,
    @SerialName("amount_text") val amountText: String = "",
    @SerialName("source_id") val sourceId: Int = 0,
    val time: String = "",
)

@Serializable
data class TodayResponse(
    val schema: Int = API_SCHEMA,
    val ok: Boolean = false,
    val today: TodayOverview = TodayOverview(),
)

// ---------------------------------------------------------------------------
// 客户
// ---------------------------------------------------------------------------

@Serializable
data class Customer(
    val id: Int = 0,
    val name: String = "",
    val pinyin: String = "",
    val phone: String = "",
    @SerialName("balance_cents") val balanceCents: Long = 0,
    @SerialName("balance_text") val balanceText: String = "",
)

@Serializable
data class CustomersResponse(
    val schema: Int = API_SCHEMA,
    val ok: Boolean = false,
    val customers: List<Customer> = emptyList(),
    val truncated: Boolean = false,
    val query: String = "",
    val sort: String = "pinyin",
    @SerialName("only_debt") val onlyDebt: Boolean = false,
)

@Serializable
data class CustomerDetail(
    val id: Int = 0,
    val name: String = "",
    val pinyin: String = "",
    val phone: String = "",
    val address: String = "",
    @SerialName("opening_balance_cents") val openingBalanceCents: Long = 0,
    @SerialName("current_balance_cents") val currentBalanceCents: Long = 0,
    @SerialName("current_balance_text") val currentBalanceText: String = "",
    @SerialName("change_cents") val changeCents: Long = 0,
    @SerialName("change_text") val changeText: String = "",
)

@Serializable
data class LedgerEntry(
    val type: String = "",
    @SerialName("type_label") val typeLabel: String = "",
    val date: String = "",
    @SerialName("date_label") val dateLabel: String = "",
    @SerialName("amount_cents") val amountCents: Long = 0,
    @SerialName("amount_text") val amountText: String = "",
    val description: String = "",
)

@Serializable
data class DocumentSummary(
    val id: Int = 0,
    @SerialName("order_type") val orderType: String = "",
    @SerialName("type_label") val typeLabel: String = "",
    @SerialName("order_no") val orderNo: String = "",
    @SerialName("customer_id") val customerId: Int = 0,
    @SerialName("customer_name") val customerName: String = "",
    @SerialName("business_date") val businessDate: String = "",
    @SerialName("date_label") val dateLabel: String = "",
    @SerialName("amount_cents") val amountCents: Long = 0,
    @SerialName("amount_text") val amountText: String = "",
    @SerialName("time_label") val timeLabel: String = "",
)

@Serializable
data class CustomerPrice(
    @SerialName("product_id") val productId: Int = 0,
    @SerialName("product_name") val productName: String = "",
    val unit: String = "",
    @SerialName("price_cents") val priceCents: Long = 0,
    @SerialName("price_text") val priceText: String = "",
    @SerialName("updated_label") val updatedLabel: String = "",
)

@Serializable
data class CustomerDetailResponse(
    val schema: Int = API_SCHEMA,
    val ok: Boolean = false,
    val customer: CustomerDetail = CustomerDetail(),
    val entries: List<LedgerEntry> = emptyList(),
    val documents: List<DocumentSummary> = emptyList(),
    @SerialName("documents_truncated") val documentsTruncated: Boolean = false,
    val prices: List<CustomerPrice> = emptyList(),
    @SerialName("price_count") val priceCount: Int = 0,
    @SerialName("prices_truncated") val pricesTruncated: Boolean = false,
)

// ---------------------------------------------------------------------------
// 单据
// ---------------------------------------------------------------------------

@Serializable
data class DateRange(
    val mode: String = "day",
    @SerialName("start_date") val startDate: String = "",
    @SerialName("end_date") val endDate: String = "",
    val year: Int = 0,
    val month: Int = 0,
    val label: String = "",
)

@Serializable
data class OrdersResponse(
    val schema: Int = API_SCHEMA,
    val ok: Boolean = false,
    val documents: List<DocumentSummary> = emptyList(),
    val truncated: Boolean = false,
    @SerialName("order_type") val orderType: String = "",
    @SerialName("customer_id") val customerId: Int = 0,
    @SerialName("customer_name") val customerName: String = "",
    @SerialName("date_range") val dateRange: DateRange = DateRange(),
)

@Serializable
data class DocumentItem(
    val name: String = "",
    val unit: String = "",
    val quantity: String = "",
    @SerialName("quantity_text") val quantityText: String = "",
    @SerialName("unit_price_cents") val unitPriceCents: Long = 0,
    @SerialName("unit_price_text") val unitPriceText: String = "",
    @SerialName("subtotal_cents") val subtotalCents: Long = 0,
    @SerialName("subtotal_text") val subtotalText: String = "",
)

@Serializable
data class DocumentDetail(
    val id: Int = 0,
    @SerialName("order_no") val orderNo: String = "",
    @SerialName("order_type") val orderType: String = "",
    @SerialName("type_label") val typeLabel: String = "",
    @SerialName("customer_name") val customerName: String = "",
    @SerialName("business_date") val businessDate: String = "",
    @SerialName("date_label") val dateLabel: String = "",
    val status: String = "",
    @SerialName("status_label") val statusLabel: String = "",
    @SerialName("total_cents") val totalCents: Long = 0,
    @SerialName("total_text") val totalText: String = "",
    val notes: String = "",
    val items: List<DocumentItem> = emptyList(),
)

@Serializable
data class DocumentDetailResponse(
    val schema: Int = API_SCHEMA,
    val ok: Boolean = false,
    val document: DocumentDetail = DocumentDetail(),
)

// ---------------------------------------------------------------------------
// 商品价
// ---------------------------------------------------------------------------

@Serializable
data class ProductSummary(
    val id: Int = 0,
    val name: String = "",
    val unit: String = "",
    @SerialName("price_count") val priceCount: Int = 0,
    @SerialName("min_price_cents") val minPriceCents: Long? = null,
    @SerialName("max_price_cents") val maxPriceCents: Long? = null,
    @SerialName("min_price_text") val minPriceText: String? = null,
    @SerialName("max_price_text") val maxPriceText: String? = null,
)

@Serializable
data class ProductsResponse(
    val schema: Int = API_SCHEMA,
    val ok: Boolean = false,
    val products: List<ProductSummary> = emptyList(),
    val truncated: Boolean = false,
    val query: String = "",
)

@Serializable
data class ProductPriceRow(
    @SerialName("customer_id") val customerId: Int = 0,
    @SerialName("customer_name") val customerName: String = "",
    @SerialName("customer_deleted") val customerDeleted: Boolean = false,
    @SerialName("price_cents") val priceCents: Long = 0,
    @SerialName("price_text") val priceText: String = "",
    @SerialName("last_price_cents") val lastPriceCents: Long? = null,
    @SerialName("last_price_text") val lastPriceText: String? = null,
    @SerialName("updated_label") val updatedLabel: String = "",
    val differs: Boolean = false,
    @SerialName("gap_text") val gapText: String = "",
)

@Serializable
data class ProductBrief(
    val id: Int = 0,
    val name: String = "",
    val unit: String = "",
)

@Serializable
data class CustomersWithoutPrice(
    val count: Int = 0,
    val names: List<String> = emptyList(),
)

@Serializable
data class ProductDetailResponse(
    val schema: Int = API_SCHEMA,
    val ok: Boolean = false,
    val product: ProductBrief = ProductBrief(),
    val prices: List<ProductPriceRow> = emptyList(),
    @SerialName("price_count") val priceCount: Int = 0,
    val truncated: Boolean = false,
    @SerialName("customers_without_price") val customersWithoutPrice: CustomersWithoutPrice =
        CustomersWithoutPrice(),
)

// ---------------------------------------------------------------------------
// 元信息
// ---------------------------------------------------------------------------

@Serializable
data class OrderTypeOption(
    val type: String = "",
    val label: String = "",
)

@Serializable
data class DeviceInfo(
    val label: String = "",
    @SerialName("paired_at") val pairedAt: String = "",
    @SerialName("last_seen_at") val lastSeenAt: String = "",
)

/** 设备稳定身份（2026-10-24，只用于电脑端「同一台手机合并成一条」）。 */
@Serializable
data class DeviceUidInfo(
    val uid: String = "",
)

@Serializable
data class MetaResponse(
    val schema: Int = API_SCHEMA,
    val ok: Boolean = false,
    @SerialName("shop_name") val shopName: String = "",
    @SerialName("app_version") val appVersion: String = "",
    val host: String = "",
    @SerialName("server_time") val serverTime: String = "",
    @SerialName("order_types") val orderTypes: List<OrderTypeOption> = emptyList(),
    val paired: Boolean = false,
    val device: DeviceInfo = DeviceInfo(),
)

@Serializable
data class PairStatusResponse(
    val schema: Int = API_SCHEMA,
    val ok: Boolean = false,
    val paired: Boolean = false,
    @SerialName("lock_seconds") val lockSeconds: Int = 0,
    val device: DeviceInfo = DeviceInfo(),
)

// ---------------------------------------------------------------------------
// 全量快照（2026-10-24）
// ---------------------------------------------------------------------------

/**
 * `/m/api/snapshot`：一次拿全手机端要用的数据 + 服务端算好的缓存键。
 *
 * `entries` 的键**必须原样**写进缓存，不要自己拼（见 `SnapshotStore.canonicalKey`）。
 * 值是每个端点**完整响应体**的原始 JSON 字符串 —— 与逐页请求拿到的字节一致，
 * 所以离线时可以用同一套 `decode` 解出来，不需要第二套模型。
 */
@Serializable
data class SnapshotResponse(
    val schema: Int = API_SCHEMA,
    val ok: Boolean = false,
    @SerialName("generated_at") val generatedAt: String = "",
    @SerialName("synced_at") val syncedAt: String = "",
    @SerialName("entry_count") val entryCount: Int = 0,
    // 2026-11-01：同步区间与「离线备份列表」键。断网后任意时间区间本地筛选就靠这一份
    // 覆盖整个区间的底座列表。旧版服务端不返回这些字段 → 默认空串，客户端降级为原行为。
    @SerialName("sync_from") val syncFrom: String = "",
    @SerialName("sync_to") val syncTo: String = "",
    @SerialName("sync_months") val syncMonths: Int = 0,
    @SerialName("backup_key") val backupKey: String = "",
    @SerialName("orders_truncated") val ordersTruncated: Boolean = false,
    val counts: SnapshotCounts = SnapshotCounts(),
    val entries: Map<String, String> = emptyMap(),
)

@Serializable
data class SnapshotCounts(
    val orders: Int = 0,
    val customers: Int = 0,
    val products: Int = 0,
    @SerialName("order_details") val orderDetails: Int = 0,
    @SerialName("customer_details") val customerDetails: Int = 0,
    @SerialName("product_details") val productDetails: Int = 0,
)
