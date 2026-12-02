package id.qrislistener.app

object MerchantApps {
    val ALL: List<Pair<String, String>> = listOf(
        "com.gojek.gopaymerchant" to "GoPay Merchant",
        "com.shopeepay.merchant.id" to "Shopee Partner",
        "id.dana" to "DANA",
        "com.interactive.qrisid" to "InterActive QRIS",
        "id.co.speedcash.merchant" to "InstaQRIS",
        "com.bca.msb" to "Merchant BCA",
        "id.bmri.livinmerchant" to "Livin' Merchant",
        "id.co.bri.merchant" to "BRI Merchant",
        "co.id.bankbsi.qrismerchant" to "BYOND BSI",
        "com.grab.merchant" to "Grab Merchant",
    )
    val PACKAGES: Set<String> = ALL.map { it.first }.toSet()
}
