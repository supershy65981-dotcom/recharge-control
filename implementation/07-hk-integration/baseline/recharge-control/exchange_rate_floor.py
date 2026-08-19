from decimal import Decimal, InvalidOperation, ROUND_CEILING
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET


ECB_DAILY_RATES_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
MAX_RESPONSE_BYTES = 256 * 1024


class ExchangeRateFloorError(RuntimeError):
    pass


def _decimal(value, label):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ExchangeRateFloorError(f"{label}不是有效数字") from exc
    if not number.is_finite():
        raise ExchangeRateFloorError(f"{label}不是有限数字")
    return number


def parse_ecb_daily_rates(document):
    try:
        root = ET.fromstring(document)
    except (ET.ParseError, TypeError, ValueError) as exc:
        raise ExchangeRateFloorError("欧洲央行汇率响应不是有效 XML") from exc

    published_date = ""
    rates = {}
    for element in root.iter():
        time_value = str(element.attrib.get("time") or "").strip()
        if time_value:
            published_date = time_value
        currency = str(element.attrib.get("currency") or "").strip().upper()
        rate = str(element.attrib.get("rate") or "").strip()
        if currency and rate:
            number = _decimal(rate, f"{currency} 汇率")
            if number <= 0:
                raise ExchangeRateFloorError(f"{currency} 汇率必须大于 0")
            rates[currency] = number

    if not published_date:
        raise ExchangeRateFloorError("欧洲央行汇率响应缺少发布日期")
    if "USD" not in rates:
        raise ExchangeRateFloorError("欧洲央行汇率响应缺少 USD")
    return {
        "source": "ECB",
        "source_url": ECB_DAILY_RATES_URL,
        "published_date": published_date,
        "rates": rates,
    }


def fetch_ecb_daily_rates(url=ECB_DAILY_RATES_URL, timeout=10, opener=None):
    request = urllib.request.Request(
        str(url),
        headers={
            "Accept": "application/xml,text/xml;q=0.9,*/*;q=0.1",
            "User-Agent": "recharge-local-console/1.0",
        },
        method="GET",
    )
    open_url = opener or urllib.request.urlopen
    try:
        with open_url(request, timeout=max(1, int(timeout))) as response:
            document = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise ExchangeRateFloorError(f"欧洲央行汇率请求失败（HTTP {exc.code}）") from exc
    except urllib.error.URLError as exc:
        raise ExchangeRateFloorError("暂时无法连接欧洲央行汇率服务") from exc
    except OSError as exc:
        raise ExchangeRateFloorError("读取欧洲央行汇率响应失败") from exc

    if len(document) > MAX_RESPONSE_BYTES:
        raise ExchangeRateFloorError("欧洲央行汇率响应超过安全大小限制")
    return parse_ecb_daily_rates(document)


def calculate_usd_balance_floor(
    checkout_amount,
    checkout_currency,
    rates,
    fixed_buffer_usd=Decimal("0.10"),
):
    amount = _decimal(checkout_amount, "结账金额")
    if amount <= 0:
        raise ExchangeRateFloorError("结账金额必须大于 0")

    currency = str(checkout_currency or "").strip().upper()
    if len(currency) != 3 or not currency.isalpha():
        raise ExchangeRateFloorError("结账币种必须是三位字母代码")

    buffer_usd = _decimal(fixed_buffer_usd, "美元缓冲")
    if buffer_usd < 0:
        raise ExchangeRateFloorError("美元缓冲不能小于 0")

    usd_per_checkout_currency = Decimal("1")
    if currency != "USD":
        normalized_rates = {
            str(key or "").strip().upper(): _decimal(value, f"{key} 汇率")
            for key, value in dict(rates or {}).items()
        }
        usd_rate = normalized_rates.get("USD")
        checkout_rate = normalized_rates.get(currency)
        if usd_rate is None:
            raise ExchangeRateFloorError("参考汇率缺少 USD")
        if checkout_rate is None:
            raise ExchangeRateFloorError(f"参考汇率缺少 {currency}")
        if usd_rate <= 0 or checkout_rate <= 0:
            raise ExchangeRateFloorError("参考汇率必须大于 0")
        # ECB rates are quoted as units of each currency for one EUR.
        usd_per_checkout_currency = usd_rate / checkout_rate

    estimated_usd = amount * usd_per_checkout_currency
    minimum_balance = (estimated_usd + buffer_usd).quantize(
        Decimal("0.01"),
        rounding=ROUND_CEILING,
    )
    return {
        "checkout_amount": amount,
        "checkout_currency": currency,
        "usd_per_checkout_currency": usd_per_checkout_currency,
        "estimated_usd": estimated_usd,
        "fixed_buffer_usd": buffer_usd,
        "minimum_balance": minimum_balance,
    }
