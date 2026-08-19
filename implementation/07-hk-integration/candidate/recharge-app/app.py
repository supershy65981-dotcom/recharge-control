from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse
import asyncio
import base64
import binascii
import datetime
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

OUTPUTS_DIR = Path(__file__).resolve().parent
if str(OUTPUTS_DIR) not in sys.path:
    sys.path.insert(0, str(OUTPUTS_DIR))

from session_profile_adapter import (
    AideSessionProfileAdapter,
    INVALID_SESSION_PUBLIC_MESSAGE,
    SessionProfileAdapterError,
    normalize_session_profile,
)

app = FastAPI()
DB = "recharge.db"
CONTROL_INTERNAL_BASE_URL = "http://127.0.0.1:8787/internal/customer/v1"
CONTROL_INTERNAL_TIMEOUT_SECONDS = 12
CONTROL_INTERNAL_MAX_RESPONSE_BYTES = 65536
SYSTEM_MAINTENANCE_MESSAGE = "系统维护中"
CONTROL_ENV_FILE = Path("/etc/recharge-control/yika-console.env")
CONTROL_ENV_EXPECTED_GROUP = "recharge-control"
CONTROL_ENV_MAX_BYTES = 65536
CONTROL_ENV_MAX_LINE_BYTES = 4096
CONTROL_ADMIN_TOKEN_PREFIX = b"CONTROL_ADMIN_TOKEN="
JSON_DATA_GUIDE_FILE = Path(__file__).resolve().with_name("json_data_guide.html")
BRAND_ICON_DATA_URI = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAIAAAACACAIAAABMXPacAAApyElEQVR42sV9f7AlR3Xe+Xrm3n272l9vd7U/JaFFSEL8NGBCBRIMJBAEClGMXA4kTuEUBiqGCpgYQyCmMOAimMJxSAIIYwQY2wiDAolBNoXQD4QwQmAjEFAISSuxaFe7+3ZXu3vfe/fO9Jc/erqnu6d77rwVVb6ixNN7986d6R+nz/nOd76D5eVlMS8KheZHAGTwM0TE+6X/goAQISGS+HPn3dGbEF8WAhFm7yT6Ofp43z1QBPNuj/Yq8W0DIsnHzz3IkNGAiLJjTxG67/Uv1PycG32AzcdFBHMf0N0Uet5Bwl4p98zt78M35Eef80ff3BYy39fOfXz7SCyjYIjgDQya2WxeZgIwf+VGV4cAQm8gYLaQBF8mvWODcCj9z0UP478zuj4zwzjwFd0sZP5s+rdmPs7ezeEPUXNR92ZAmf9C6gv9B2b3CQm3XOx2m7Pt/Jtk+xFrx5gdO0p2bobMNfKbM7oYe+cRA3aa+zq6LzWbAxC7FTw7R2XvAt3vBGBuEKn7pnQXKXXPAEGQuG+2B1D73wgPhM6CtaMJaw7QtdjeiHPeFkDvqnFPxM5UeEsZnk0WmFMzWHHt6dXeMKW000ER+IPn5qqZveSwojGt9gSAAqCgoJqhGXYoIPmL1JlJ73iYazIx3BIl1wVpx58ktdYkzXXdlmrnxvvBLFxz+/SGjnY1tzsAUtrphDn6vAt5U+6Z6XbOBe58LotCKaWUcu+S/KEUOTqhERO4AwkJ18mdMJznabjRR/jmrrH1LwJrDkKrBTsj1FrXda21JnW0FILR67lJz4ETETRuqDfeueXevZZSqijKolDtX5geOH9xI2cWvM+6J+5fxnBvjL4r43F6iyY1eWw8i14XGiLUZF1VdV23poLMfavz4BuTHiwEYHkyEX/LWNNP/6aF0fQqoCzLoijaGXUHCQa5wGszB8gfdylDn7yB9hGadYDmIBtgqRAclK09rLxpoHcgdKKidmYZrZvl5UnXGei3rGVRlqOy52l/LhOAdl3TGsyM09kTozQrLr2rh2ya+M2056V91XVdVdVc36zdB+HvlfMHBzmPwKgclePSvwP2LsbcsvU9geRH2h1pvadclBo52s53atd7ZoExGJ1hYQQk8BgpRVmOx2OlVDYQsw/C4FyFiwPQs7V9zxfAeDwuR6Uw4VAOCuXMxrT3wdCydi9nTgCKwPNGh8T3AzERE/uj90zOrrPWp7EjU5bd6NJ/Ut+DaLAHUvnjIJEfYv7WOF3Kn2eGzm+/gYaLv21gMv9TzYiT4TMMidaTb/ZjRpFgPHqgjK5ZYi6GFhmNRmVZsncPhX+Fw4KCKzYxUbivx+Nxd7i7Fi31ZfAHpftIaP6RaDhS71wL5NAZyugGurFk442vaWeT/vYdjUZFUTDjvPnIAsxXQVQTNPc+iBn9pIljd2V1obXwPZ0nZAIuYxYa6Rsd5GPo/BQNwuiQ9S8DM61p5mCuI0M720paU8bggvYrW3cz3BnRqHDAs7JjL5B7A3xLze6uz20Ohl8JAxuGwFN2jTN1GuUAKDK1Dmj2Qc44OwQTdmmqKIQhgyjc+Psu4p2DUKUGHvNwyNSBHw5oCNeg68BkDhO6HYZh7hlEIEOB4chyeHg8gNFoZEOzzKzZ01AlYj9rwsyFUrhAevyRGQXkB4A5o894PphZbhSE8xF4ue3GwpwZQN+kAr1Lx18XaDGCwsuwxCgn2WwHlQwZzfIvikJ55gxrBIG7iTZBnwcUhug5K8HEQydOFKaXMroxI4JlnXyQzOGTwK69BTcajTx3B11E3USPKmtVrfHxkY6egUcvXOCHXehdgJlM11nBmQNADYaBEXsfIRG10R1mYT6RoqBMZODHDMHZAABQdsbAEOcuikIBOZ+3GxgycYKG95nH4JCDMedmsCQ7nT05uLMARSRtA5ssi3vAyChF7lAncUahKDt24fgARVH0ujeMMxKpo4ZD1iai0Im9AblvzJB0e7pJMGQ81TAqHpSPQ3hXDBBez7FFkxiwEH0a3aPJiHUdeaVU2pEiU35iF/LuW2vBcPROEfOLl9Zfy/i7zK1ZWluBAQhGz1YOr59ecTDrmCn33aYnVZBIswbLTAAGWIDcSueAvZzyXtILnqnk39xbQxgmAdmghOnICxyOdDmL5K9WTZccjO6PFhkrG6A2RHgUFHwr4zlezHnrTDio7OzW+CJw6YeU68FwcaHP/8nD1OkcWoKPlLxBYGAStOPIgk0eHlEy0p/4Mu2tKbiAzXeh+nCSTiLMT0B04g8yBSg1eVcRL8H5D/8iOSQ1lN7ZgAJqrV3g1k48IGTZxVvcAZAipAT8CQ5xATHPgRbRpNa6CV68954+PTl+/OTK6qpSSrybbnwvm6A3y7zZSIgPoO4vzTHgZabgRyzmWkopiJyZTLZvX9y961ytCWBIYi5hCZSiyZp5WXtaskVpwxYwBzwF2B6k1+yshZNoR7/WRVmY9X7s6NHrv3zj17/x7Tu//+ODDx47fuLhM2eWq1o7Ap7/OREVpI59vCTEPWMcOsgvmpDUrgxqQimoshhBqZWlH9/w1et379rpUvCGciK95DD/Wx2NI5s9nUwm/mdMALxuPE477JCeSBSZnyVML7tp1lqLQCmIyHVf+OKffOK6r974jTNLJ2XdwsL69eOFUVmMykIaW8Qo2vDpEcbMaZNzcAs8A46DSaZik2tUgEAAhSNHlp7xtEtvueFzWpvRZ9J14rwFp+t6Opvl1mXZ3TfIAdTwE+/BShriVziIwfypquqyLETks5/7wtvf9YHv//2PRhu3bN2yaeviolC01pRmk/om2Ldg1qE0Vkh7SVthQKzwNjnd9NCuhXb1o2FNgKJLUbOHT7ztLa9t9qixjfASXoF9TswNPROUC8nR7gDPJSjLsgEh1n76d/Lp6Vdd12VZHls6+isv/82v/vXN5+zYs3XLRgrrum5Wc5P1BGP+r7RvQOrZ6UfnTDtQzNxrE9ZCQZZOnLjsovO/c/v1WmsRUVAugOBQLkF7CK2urqZIzQJSdYldMiDdOCQIyPGgzej/zZdv2Lv/WTfe8t19j7l406b1Db+DDpygQ5Ibzguts2pyyM6YwYvJ6ENPUdZZYuZSfK7Z85xaFeXq8WNv+s+/YRwzpZSL7DgP7UgmkIE4w2g2GkWwPJn43i/J0Whk4WzpWzfMUoB8Wx/FKVVVl2V5zcf//Ndf8VuLey7YsGk8W60sD9VYFXg8FIbARlOm0DoAge/enlGtn+vZpYBP0l2o9jcKePj0yv4Ld33v9i/N5wIPcEOSO6AFHRi6mzZRPSf5xw4BC6lwP3qZ0f/Yxz716694w+79Fy0slLPV2g1NeCm2wYRdzw2r1fd2HIjsMa7cWWUm1V/gCb86xomgimJy9OBb3/gbIjKbVXMQpEdAP20i58lkAo8wRJGyLEdl2e/P5Ll/WYqHsTzXX/+Vyy9/+e79lwi1JVjQpysyxd6EUJMWfWvOXoMhoilV8LxJeGSXJsoPEv5Bjij4NiqlzqzMtm0Z3ffDr5scbyftMrQGxgPY0zsAXoEGe4AVrqXaJI3ViZAsy/LwocNXvPQ12867SKTWLfgBwsFnwbpvU92huaF1iADlzA0Aelhl62taUj79PHTn3AZgQMhTh3729je/TkSqqkKc/GKUSUA+d+GvpqBCJuIXTyYTP1AwI9U9A+Jln9oBSaSo8YU1i0L94+dc+Y3bf7Bvz85ZVYkXzkrr87CtV7CkKcQZMS/753kMDFwg2nUPC3NReoE/CKDUqTOTc0azwz+90xy/wDDHvxOaeX5cZweENEmFiInuAWEdUkYCWewC+V3ktta6KNSn/uyz37jpjn17ds5mM28QTdDBdtRaUBGJNH2bBUDLBW6vAZtaj1nYaI02HCBlD+0mfCuUOnNk6Xff+gZzXCFVu8FhBAMK8umF0LvxvCAIhFqPxuOWCZHnhZPuWzI+j/EQKUpBhDvPf9rqrNywodSabhm4zwalkX4RoSqUQhDv2SxIyN9OQlQMrX7ATQ/hQ0BkMjkzGsnhA3eY4AsKLa7Z7/2TgGK2pozT1WlUgeoCr5J+9shFnvMSsiHXg/58BL4QUFWVUuVHr/nzIz89tPeii6qq8jYtmUjkNXeqABEcWzo5XZlKPRVdixQitd0tIfKTA0noKKawP/jxO1vu7LoFWb73ne/+fWP9C1X0UofjHdA60CF9uvXEGEChlhokZTAObtP1FGnk5iMz+QZv+OBHrl2/fZeua1vhQwQVMi3UaT43KkdLx44vnzz6/Muff8Xlz9v/qH1VVZmSQglcIEOroUFvKCKaoiwf0vpZAKBATVEQLSIUBdY0f9IUTV2oYjar/vWVLxCRQhVr9S8bGr07eDKEioi0C5HSgxLB7mkwDIRAiIA3UStEa10Uxfe+d9cd3/runvP21XWVKrl0y7S5h9FofPDgocc+5fwP/8H/fvaznv0PgP5jKMSCKE+ZpIRKbFF89KxsAfWwRmzI6c9UXEaPYWN+/j//7wapagWp42SwjQDapI0ui+LgPff86iuv+IurPyQida1JnTl+EGeQka8jDJEii3TRA6RFhP7anwexDOTKO84E49y9qXahJAvDiLV/U9cQGST5lq99a7x5kwGffVgm/ghZlMXPHvjZv7zql8zoV1VVFIVI0U00WtgZkX/Zc1ranEeylg1rJSINrAtyQBUyfLsgH+Ai4bIshydbUrdi/B8qpWaz6fmP+SfTiuPxKMST/QVIIZTC8sps/br6wfu+bSLnKCvp10pKqlCZnXwzf67Fam3RSORqAT3jQXI6nfrlaWGJknPzWxKx9KTfMhSexJlsvvLAgQeOHT+xsG5dB0SkNxEQIZQ6efjQ29/yusgPSRIUKfPZgmsafQxGb9gpO03QvnMcnc7XKNj0QpOCH3armEfnc9/6wE8frFZm3lpmp2i+8YBms9mGref86q+8xGkoNORyoJ9Fi17eP/LU6x72J2QAH42cx1e2Vihv3lRQ8Y1MtDY/B8DcQx08dExq+oW/zRncOhAwGY/Tk5XHXXbx4rbtIqJUsx19FyJHK2KemNhBR+YwG9GPgAVZ5K5uCHMXz2HMvgmCkctIeqLsXUrJoNspLExXV6Uo4Y0IfAqTF0jNprONG0YGOJpbCTyQjsvQ021sI1qGIeeVfrTAAjCHlATkmH0NByL1LcpxnynsN4Xs8v/Yxyg2X7eysiK6puWf0gPd4KwnTL0gqyZ5Hehj8OysODvMOpcsY3xZ5IF2SKZqAx41xK1FpmsmkC9yUi1zOtKRSBJXvVkKD+osSXnb4hYpRsHyR/pcWrewcHhpkmWm0oPfMtMOydSIwS9BtEPM9EaJBmHg9DNV1jCkcksFM+wGNcoH+BaETPkYWW7unt3nCmqT2vaY7GxiEzhOHDdtPOfHdz/wd393p/FBpcvm8SM2zKMxI12s2n/OJmJ7zt1sg/SLcsJEip4HxyG6XoMUaFq1ol07d4hosoF8fT432i3RuAKgfsvb3ikihIr8SqSqX/uMfjLzCKST5skzI386MA3N93mDiLFXmxFDt+Ip0Oo4+2Jdc+V9e3duXVysahcE05r45uCxsCRrXe/afe71f3Xr1R/501GhoFBVtdWGISnaV++hZvolyd9q+3895UpJd5uRv91T+sC0D5qBr5vzQjUMS4DuVPTq3tjrEfXXE0Ggtd60eesTH3fJ6dOnxCVLGrJm45HQO6hI2b1//6tf987ffcf7RGQ0Kk2RrFKNCpSa/+p7D0XqWtdVrbV2k4GeKgVm63YSrj3mqQamatyLt73trR4vzKvwsxPVt8w9OD55xtdaF0rd9cMf33zTNzdt3siA5G/Ke2y05T3F5i2b/uq6L17zqU/PZtPNmzduPGd9VdWz6Ww2m1VVVVV1NWte1ayqZtVsVs1mlfnZ/NX+bP6zmk2nUKJUYVi3qlDmnPcFf/o9wIyOZaLqP9ZYEzSEMy+tGBz1y5OJhEBcWZajcpQDp7CGagXUdV0UxU233Pac5/3angt219XM5r8RJnmtY9ocsiwUHj515szx02rdaOvm9U1yvRihgc00DRMUcNyFpuSN2qHbQCEkqatar18oti9u2bFj8aL9+5/0xEue+YxfePrTnyYNXUOLsC1leeRInKvzFRGBpvZzwjGhdnl5OZIJLUejUVn2iVp5LN38fDQOk3GzHn3Js44sTTZu2qCp/c+F1bXBlYwIWq316urMEG89VqJ49axgTEn0l1ijQlpr0ZrTWTVdXea0EqX3P/qCF7/w2a9+5cuf8PjHmSSwsXNNedcaJY/gCayiI/PYgnHdD06WlyN5p4gXtDZtIzs3jsNj6EDv+8MP/fZvveu8x1w0m81a+4khnAqLHYUieV4yWWIaustU+4kEADC5MkApap45Mzl5/Lgo+VdXPO8973rTYy+9JMmESJHneuJueJSOeAKS+8Yj59piiXKUo6XMT4d130BNVSgR7r3wWcszvX5dUdfaJ4Owg9ugW4PZCgsSEgirtHxFa88ABIIvHj+u1WQTgUhRFFrrBw8fkWr61je/5l3veLMJQQJzFGVKBqsxwmPZrGSoiQBUVLvtZ7L6Hc3YZWZaRdh4kyJ433t+58TP7ldKeeXsfoUs6OuSeUs/ZJD7o5/Ki0XJL6CN/EJ8g2RV1bXWe3fv3LPvvHf/3v94xrOvnE6nRVFUVY2uNGheABZpeNKtqkSVmavtwfJkEkXhNiEzb6rXosxpiFkvvOLf/vWXbn3UxfuXl1fiEoNuftETzPLYhYlaQOvSIa0w29bIQRCyUtiiHAsL6w8cOHj+3sXvffv6zZu3Gv9tuBmQOdTEaa44EJPJxHOMQOokO3ruuEPyoh8CTa2U0nX9mCc+//6Dh3efu62azQjka2kCA9MSIYC4+gi+1IOSVM7NHk10uafOmyDChdHo/vt/etFFe+++62s+NUj6tbkHHNcrKyv5fIDv1UJkrlDD4KoN8WiCxiVVRXHHrX+5uGl88NCRhfXrPc5mLKDS0naFoZsTcWsDvDi8eYLJ4h6ns6SsxkOTk1uZTc+7YN9P7j78sn//elM6OECwGnNTt5GuWGSOlGMBnQUEuCb+elEUdVUvLm679wc3P/6xFx740b2FKgqlgjCMHjDblrQ66puKK+z9rA6kpYTClXAw0hOwQpYtHdjL6mBW1edduPcvPvnJz1x7XVkWFkPMRrYQpor04HMbYnCTYRGyiQN8J88n5/bbOMlX5cV13o2WKWpdmzD7Fa/8Tx//6F9u2H7u4uJmrbWua89SSNdCwIk30SsNyxXRdn+wd2JPRU+fOeQ1AnL6zJlNG9Y9eN/tdv2CwrwebCjs2aEyZunpgMmCpIXI5iKt7MXNmcrGUaiUMgDANX/8RzfceO3+C849ePdPjh17GCjKclQWhREAb0m2IcYC+tR+BGI57sQxMx6c8o2rGkjCOGXMFopo5mPL5s2HDhy8+o8/KSJVXXOeJj9iSjKHlHE0S7wrXdzugATruqF+PEJtXANNmq1w7bVf+MCHP3Hb3363Xq2KDQvnbNgwXjcuW7WKAKUI6wRM3Yar8CG6ee1AAF3Cc7wJEVoBY/u8Cjh5enLRhXvuvP1LZF7eeL4faALk/kh4Mml40SREtKsR01mG3pCS4EG+aa2LsuGe3HPvPV/64k1/89VbvnfXT44tnTx1aqKrSrRutH0DsrxqWhXQY91KupeBCGU0Xjhn0+KWjQCrukZczdfZ7GhUTn52371/e9vn/9HTn1ZVdVGouRJySfNsZmDFuqFBGxzxivR801uWsRuaGWJDik7kngbW7hiSYa1rw0F3bzh69OgDBw8dOnR4aenkw6dWhCRrF/EarVpWNUVUqaBKXc9YU5VwzLsmy13rcjw+fGTp5lu++dWbb0NR7N6508Thnuwt2xJ477Auy+LgPQd+5y2ves+732YJemtB6CzjFoBOngH2MCtjsfTOFuuB25hJa1AGbR3DcS+KQsi60lqogKIoduzYsWPHDnnyE+Tn9/rBXT983Rt/7ys3fnvfebtM6t+DJVqWI6yJ07oeb9p489dub8jSAywPuxuiK9AR7hsCDRbkX6YcJcC4tGaMn1qZV8A3JGh0fBZL1PCqKiLIDW1pjzsqENVw2ydVShkb8qr/+F8+8rHP7N27q65brlKzxggfhgEwndbQyw89cEdRjrQmkJiAIea37wxwbqj/x3SN2NwAuMN74SMBsOZNGyJw1O8NEMJFTWqo1qZS4bFP/KX7Dy5t3bql1toVqLkZiLR1lk4cv/vOL19w/nl1XRdKcY4LmuxEAVKvdibA3bBiRKbINs9ATxzQRak4V/g3w+ITBvkm9vpRHSlzxB197H+WZWGKft/6ltctnzqjigKujLVNTRPhA1Uz/dCRpb7cbk5Yrh2fnHWn6x/AJjJp1M2RoiZiTaK4MljBLClAYtY2ejXjkCsQR5KiApLmnH/hC567ece2qqqi5jW+TLtxPFVRsJoeOfxQ5ISlDSz6iMtM18c6KMJJmCX610hIx+rCDVnpt4FCr8xwT9mr0pgVZiTifHooW75j2+LmjaPV6Wpcqx1TQygUmc2s0gy9L+AgqaD087IPjKOv95JSK0De4UHAwsBAQCkpBM1BrKQ0MYydPEW0fbVJGjNMTTfpkCDrR9ZSFBs3boxwf8YrDr2163Mk55RYVbnwjZEnMYcDFswXs8rwgfp3hlfaJ4YfNRFEn9or7PhGp9/KysrKKkejceKQ6hxjGI+3bt0cqLchKVIWwnIICpUj4Z/oVpU5zlqFgGSdHgTzWkJ6wAezEGk3fR4e0VmB3da5zqg7J7m5CL7IQJvfuuPvjx56cFQqowkVHZm+1oGmFIo7d26XtZd5MKN4Da9kjS010deW6lcGJfv7IDAjidrDXE6WEcXHPpDX3U3waqMHb5hnpIj80f/6E1nYwHiPdpYd1Op0uuvcHefv25f24ygYrlwYFXb4O8Bvbei6JaS+z0HtZ0MU79k2THBw51YXIWGWGBcuWZyXWuvZbDYajW648ebrPn/Tnp07dK39x/XY3w0aUSi1PFm55NJHC6BrjY4nJFgLdT61mMxnS79sXpDvqJtvUotM3xV3Wc0gPRbRE+iUCNtC8Ra3CkPQeME3v9C+8iTobQan3jxW6uu33Xb5la9a3LaNumaqsNfDggBg+vDDz/2nTzPndqnKnjRhohqQsRKC3wDZR39Kz0sLjpOhDBSkuCSAL3VVKE/J1TnMbVKLoa5N0LezKHC2cuftBx944IH/+cGPvff9H1vcvnPduNCB9EQr49dy2iG1poxGV730iuT4MkOAaA0qhinBmkJtivjsRA7p891Z+Ow0iIVAk0rJGz9e3fR9tbiJq5WMFWe1AFJpWShZa6xqbhpLqeSeB+X9/0EufyqrWgrAJMSv+jevOX7i4aIoo6aallBDVSiDoxttCV3XEOhWTpQPHTl2149+Mluudu7dC1C3LAybs2z6EzXuCiGFwvHjp570pIsuu/RSrelUO+Zhi15ONNP1I0JQBFIytYmyjcR7Fn7ntmrNouBPDur3f1JkI6REUAdlWshVFCgZQSbcvF1e+FSr46DrUpUf/NBHP/vpaxe2nV9XtagmTe7JCElSua51+yAiMh6NFhe3lzuKqq5oLT/MP74+YCs6RKWwcvzIa1/1BhGpdT0qCmbIoJxn4huH2LU6ChPCQraSZdJLTczq8qaoOtbtk6Lgi9/JL35Hbd1EajQ9m2BDcIjWVArrx3jwMD/zJrnqmVLVgNRFUWg923neU7Ws37BhwWTS7b+ssg692NfJ3wT4TCO6aCS32irNCCzz8r3GJTl1evncczfde9fNubW4phxUv2hf2W00LD17DWnmZvdVaykLfOvH+ou3yta9MpuKJpU0ivmAaBFdi0BKJQ+d4aUXylXPFNFSKNY1ReS977/62KFT+x69WDXlSl70SR1SsdhkLqjDbESwY9ttg1jOxiaSKZRiNDpz9Id/+pFPBPXiWDMzc1i7Ua+HjO+pJloVh39iX49MtxH166+BLCipjWaTl7+2uvJKAUrqh/n+fycirHSjmbY6Xflv7/vw4t49dUMMibvYwJziZJs3CtrwJPrkRR2q6fvzRiiEUpbFwZ8eevGVL7nyyisMSTTOuAczx6Fd4nImnaLWoN+OTmSfzhCg1lIo+cp39K3fwZZFmVUmK9KGm9QwKdsCPHZCnnKJvOgXjViBOSTl7W9/34mHTm5YPyY70CtJv0dY02YokCuOWwBksJGw8TzLslhaOr5167rPffrqKILsSJIxoy4vfu1bNEbJGKocvl/6j1xPA4dGA+dVH6YsUDQaW18AEE3L9XfHpJarXw0RqbSAuizL48eX/vsHP7nzgn1WXqulUTvaFUPas5DwKWgd8YZuIULLzoKIsCjLyWS2PDl9+9e+NB6PjVSIkxJkR2KRvbkKX06MLfWNYUdzJNtYJZoOD2kl6/5U1SJKPncr7zlQbN6Eum5oDIasBi+mHhWytITLnyK/eLFUtRSWnP3m//re1Yk2unW2xrxV6fP6CDCFVzAZUDJm3flLAOsWxktLD588ceSO277w+MddNptVSil4+phDdXKZ3C+RZxAIz2J5eTla7/O9oPx9GFMjos/9tfpoNdo8lroSUaIgBgY2k6FrAWQ8luNHeOcH8IQLpdamd5Y6cN+B/Zf9s1179jR1SDGiS1/H3hFqYjmgLlgZ9op1by6UUkV58MADe/Zuv+nLf3bxxRcnSSgY0i8h89fGC8pkktVZSKP1BHoGdfjDz+mjB4utC0KRpmMxGpU4o80FJUrJ8Yf4sueKGX1lx/H1b3oHCaWEjdPu0QgZCpeK67OCUIQvaAho2Ib+hjBAdaEwKkcnHp4cvPsHv/zSf37wnm9cfPHFVVWVRaKBEQcLFQ9RnKHXl6ZlRbgosyxHo/FoSMWaa3ft6I1KiVBvfblMimIB1C0v1Cm4ioIoJQKcOlzdd4161G5ldMnKsrzrrrse/+Qrdp23h7oWtPUjHlIbdfWhT7vtVIkFTqnpp6OgRKmqqo4dO1GdOn3ZL1z83ne/6YoXvcDVxvh1HGuiPCUbKyaEW8OztuzKzs3TyIzkc9sTW1OUyO9/FidPyradnFWiFAsFM+4NeQTURKl4fImvvUo9ardUlS6KRkj/t9/6B+ONm8qy0Fq10RYYZrndlJNpKTCf1AQRaq215nQ2m05nk+WpXpmM1hXPefazfvM1L7vyJZcbjp6pz2WHZxtdkh2KPIMOHM1MeyyBgObepa03BRrieT5KqfF4vFZGCQmleP+D+lEvF1mAKFPZ7gndKtv6xTzHOp7+tDpnPapaC3VZltd9/v/+8pUvkfF+0UqUkroygZVAtXKTJobWDDA3zYxGhP3eQtaN123aeM7OnYtPfuKlz/2lZ7zoXzxv33n7rKZ7QHw7uy4NPXLOVV3PwhYm8Mi4bZGeY84DWGcVxoaXKJFQSt99kHfch8WNlEq05fE2dAu2OfPVGc47F0/d36w4o275zW9++8ADB7ds2SpaSE1fydi2KFFtMxdl/QjdYeyKiBYoIWvqcTla3LZp++LWXbvOXb9hg4eUaK21UoUTX4pYm3HTm+F0WP+8BWazWTWbpUlTsOzoyOKvW7dueAcNxBX9GFTO2tolWWvPjkfyquu66fIIJVhD2xUZwLdM/nU2mznxl+77yyQFengDmWiQtY5MXo+IpHFYvbyN1kbaMlOZK3lxdqTk831JQLgCfV+JsQt/8aw6ZfR3PMx0I26uVzrBXH8JmMYpGSIKozRSpNJTYG1z1pZ0AZEt5rDtl1cPn8NG5XCAE4O1gXoZfLC1gu63in7vCSc4b7bMkI6+Gbchz0zsFtj5JI5BMkitCI8wl0B2GiipHgAYlHQ6C5nLDqPQNWcU6+m0PSIFsKqJ8SYx1mCQFfKlRphzCJkQnEtm7Tm3GW6MM+fryBkVKaZ4ThRZo/iV5NCmSKNDnFJDUjrK1UcZbf70YRW17MXa2Z9Z2afeiyXHFxkxvsw70cOF4QDSGoZvAmeTw0ykJRXobvFv06HV7ycsnQSAkarqLpvhd5bkuEECWcSuPqEMkMzuPwPZ4fkwaRJdDcLg9ZRSdGKWN05WVSVWDheZ9IByjUil0/28Cp2nuSXcySFzEoVRcRYga9UHX9M65bz0BoAe6b7e2uA+wTja1CbJuqm9TevbN/LaIXnal3mEcZnnsa4YL1GmWdQ++alP3YscPqT0SWNy9pXlGIi6+9nAfjKMWf4txdYW3vrsIAa15+lXEEMniwYcVw5z5CA7OT1m9SZ7NauRdMPWGMQhT27EvPenFQ0d78GsXV3XdW1TD/BSzuIfGGzhxmRPPLKu66qq4DdgmdcuL6kiyARoizUdeYg4rAFNGsPd8jTdm9Iv1MsM35ypdaM1XQu+VJ7MEz8lFRLLCn4/9aqqal1nNJXXQv5foypeTvKCPBtCZmZ7wdMPX8NZxw51AYHZmPpQAl1jRdutVbwiEtVSMuGLmwQXbRS3clpFeWOK8NmYj9GY4xD4UUx3ED1HeZj2/oAUygCbhg4/gZ7R1loj0UiFSRBJeV4TA65VOF7T1anWGoKkLFZkdTh3i8TdcylxCWpqzXZlSv0ilyQhP0LMZV45FJnQKJu79dkCn3VV+abS+fsdUiJcSrJpczJvBXE6ndYmmdszpiQGQTjRRCL1eF1JXwzVLMrVj863X1jzkW496+l0Wtc1gFyoDE++yytRcrJtOZaLqWGyBcfmO5Bio0uY2HnEGtQc3LJ33vXb4oZ534r0ddCjVQzTK2+1rmqfKGMcT0u9Rxesb/pXBnwPtGneIAfojamRrKVvKJD2SX6O6D7PuusL20UUt0AdcoVci6y29Z3UdT2dTjW1YVlbx9P+bE9Uv/6YnlCYCraMo6e6+ME5TN72r6pqurpqWFNO0bMFpJg3lEz1JMg7WBjkUqYrh9N9aJELGTPVtRnvCLaycTadTWczMuhW6JsENDlA+nizd0gSy8sTn/DDsGoV4oicCdBcKVWWjbRPJL+bREjY7QGVxuLmF0IhW2EJesWy/XqzAypbWsF9f0Y0WVWVNizinGYYMnL34t9gmxNulr+rmERK5swfaJ9iZwTOg5kwDSO9eYUrA4mbqIUCY4g6yQ9jgjR73u/xZqXJwvUpQUPudhpCZa/wxsxDkRSptdZ13RQbd6UJ4OsX++3u6dGHAwH20kfiAuicnk2yt8+UkCBFGnNkXybth6DVKTPc4aaloOsdTj85ntTEm0cEN/LUaFL50RrVgfbXXJfB5k8MsNx9M2yOJdQcCvoj+o21HWzloion0Npq08UxcfMFoOcjx828zJU1tWiBSCXdQJFr9OzQbUnCs5RHA+bLf/byq8hQrz5pakivO6ZrSOIlpy2Jz2uc2oBxJg5o96HvSdktYD1ZpJQo2kbYNvDwFbBynUC89h7wHw9QPdBA3J8dc8qSlVLwc3ND+r0kPfEQCnXnsLj/SajqLnDAA2zv9jYD3kbCPs0tOiXjUBuEpSn3S0bB9cWwXpVD0uEAQq82yEiFtBKezmdP9EuLYBZ2sDnGC7N77oi3VAYYNS++6RCuU/kiSJh1RqQi6pe9KKEvG9XKfLItWrVFEHZaXVjfFwH5sIHrj2I9caaaQTqQFPS2VWrdsifp72klImM3jLw64xGOp7udwo6YqccIcEQxv3qjo3aFRC1XI9jU1r200Qq9vpJ0k9HuuIFKKECqjTSRhY8YmD5JdJKE4/pmQDG355LSF/DlO0hXnpr4q/e2qJdigHF6lSLeBu0IevnpE4nUUkKIih1pE0YQWIhK+koHUbpZIo/WFsMTiIB1eBI5baLWUXBT4gQRborIa+gCMtak5RLxvjXLWSdGrp3TtqbLeDVVsA3I3Qqp0e396MqKnfZK4qQtAP/oYweXR6d6zgmkIoCIWjVCkLDGgTZi8DqLxTx/ujenGljQW+/uJmmdBSR7mvr4dmoybMNoSU5GV0EQnf6F9MvYIkEt35lr6PKp2uJm8XonZ3tPnkEPuosEMID12wK8yGsm6AVxIH0dJCZFirrnAeJ+UghDkx5rSBfopLwidiOBbs0Wgu/qunitiHJPypokqWJDGb47jg+tGKnnh7WhqI/2NXUDjcsrniR9B6uI5Fp8uTvr/TF0N+HWONBN5CKMq/1geH5j4VbRm0hheinVGbQCycFZ2+ggBDBzJIzV5oS9kW2sRSo0R6zFHJwKwR2jLWBHt5F7uHwZFpPSB4G9k5ChA8gwv0E/05xqNMrMv4NApNcxZW4hOxVwtFI2XnFkC4gyykmQ/x8LK1llKPIQEgAAAABJRU5ErkJggg=="
DEFAULT_JSON_DATA_GUIDE_HTML = """<div class="json-guide" aria-label="json数据获取说明">
  <strong>如何获取 Session 数据？</strong>
  <ol>
    <li>先登录需要充值的 ChatGPT 账号，并保持页面打开。</li>
    <li>在同一浏览器访问 https://chatgpt.com/api/auth/session。</li>
    <li>复制完整 JSON，粘贴到下方输入框后点击“下一步”。</li>
  </ol>
</div>"""
WORKER_TOKEN_FILE = Path(
    os.environ.get(
        "WORKER_API_TOKEN_FILE",
        "/etc/recharge-control/worker_token"
        if os.name != "nt"
        else str(OUTPUTS_DIR / "worker_token.txt"),
    )
).resolve()
WECOM_CALLBACK_CONFIG_FILE = Path(
    os.environ.get("WECOM_CALLBACK_CONFIG_FILE", "wecom_callback_config.json")
)
SERVERCHAN_PROXY_KEY_FILE = Path(
    os.environ.get("SERVERCHAN_PROXY_KEY_FILE", "serverchan_proxy_key.txt")
)
SERVERCHAN_PUBLIC_BASE_URL = os.environ.get(
    "SERVERCHAN_PUBLIC_BASE_URL", "https://recharge.superchange.top"
).strip().rstrip("/")
SERVERCHAN_TRUSTED_IP = os.environ.get("SERVERCHAN_TRUSTED_IP", "").strip()
WECOM_API_BASE_URL = "https://qyapi.weixin.qq.com/cgi-bin"
CDK_PREFIX = "SS"
CDK_BODY_LENGTH = 19
CDK_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
CDK_DELETE_ALLOWED_STATUSES = {"unused", "success"}
CDK_ISSUED_TO_MAX_LENGTH = 200
CDK_ISSUE_NOTE_MAX_LENGTH = 500
CDK_ISSUE_BATCH_MAX_COUNT = 200
ORDER_DELETE_ALLOWED_STATUSES = {"success", "failed"}
WORKER_HEARTBEAT_TIMEOUT_SECONDS = 90
PRODUCTION_WORKER_ID = "us-chrome-01"
PRODUCTION_BROWSER_TYPE = "chrome"
PRODUCTION_DISPLAY_ID = ":101"
ACTIVE_ORDER_STATUSES = {"submitted", "processing", "manual_required"}
WORKER_RESULT_STATUSES = {"success", "manual_review"}
SINGLE_ACTIVE_ORDER_MESSAGE = (
    "当前已有订单正在处理或等待人工确认；单 Chrome 限量模式暂不接收新订单"
)
REMOTE_HEARTBEAT_TIMEOUT_MESSAGE = (
    "美国 Chrome 工作机心跳超过 90 秒，已停止新派单并转人工核对"
)
# Legacy worker routes remain for local operator compatibility only. The remote
# worker protocol below accepts one fixed Chrome identity and never uses leases.
WORKER_LEASE_SECONDS = 120
WORKER_BROWSER_TYPES = {PRODUCTION_BROWSER_TYPE}
WORKER_RUNTIME_STATES = {"idle", "busy", "manual_required"}
SUBSCRIPTION_SUCCESS_STAGES = {"payment_succeeded", "subscription_active"}
RENEWAL_CANCELLATION_RUNNING_STAGES = {
    "cancelling_subscription",
    "subscription_cancel_pending",
}
SESSION_PROFILE_API_BASE_URL = os.environ.get(
    "SESSION_PROFILE_API_BASE_URL",
    "https://gptserve.freespaces.app",
).strip().rstrip("/")
SESSION_PROFILE_API_TIMEOUT_SECONDS = max(
    3, int(os.environ.get("SESSION_PROFILE_API_TIMEOUT_SECONDS", "25"))
)
SESSION_PROFILE_PROOF_TTL_SECONDS = max(
    60, int(os.environ.get("SESSION_PROFILE_PROOF_TTL_SECONDS", "600"))
)
ORDER_ACCOUNT_RETENTION_DAYS = max(
    1, int(os.environ.get("ORDER_ACCOUNT_RETENTION_DAYS", "7"))
)
MANUAL_SUCCESS_MESSAGE = "该订单手动处理完成，账号已经升级成功"
CUSTOMER_PROCESSING_MESSAGE = "订单正在处理，请稍后查询。"
CUSTOMER_SUCCESS_MESSAGE = "充值成功，订阅已经开通。"
CUSTOMER_ERROR_MESSAGE = "该订单错误，请联系人工。"
STATUS_LABELS = {
    "unused": "未使用",
    "submitted": "已提交，等待处理",
    "processing": "正在处理",
    "manual_required": "需要手动处理",
    "success": "已完成",
    "failed": "处理失败",
    "expired": "已过期",
}


def load_worker_token():
    env_token = os.environ.get("WORKER_API_TOKEN", "").strip()
    if env_token:
        return env_token
    if not WORKER_TOKEN_FILE.is_file():
        raise RuntimeError(
            "WORKER_API_TOKEN 未配置，且固定 SecretFile 不存在；服务已拒绝启动"
        )
    if os.name != "nt":
        token_stat = WORKER_TOKEN_FILE.stat()
        if token_stat.st_uid != 0 or not stat.S_ISREG(token_stat.st_mode):
            raise RuntimeError("worker token SecretFile 必须是 root 拥有的普通文件")
        if stat.S_IMODE(token_stat.st_mode) != 0o600:
            raise RuntimeError("worker token SecretFile 权限必须精确为 0600")
    token = WORKER_TOKEN_FILE.read_text(encoding="utf-8").strip()
    if not token:
        raise RuntimeError("worker token SecretFile 为空；服务已拒绝启动")
    return token


WORKER_TOKEN = load_worker_token()
SESSION_PROFILE_ADAPTER = AideSessionProfileAdapter(
    base_url=SESSION_PROFILE_API_BASE_URL,
    timeout_seconds=SESSION_PROFILE_API_TIMEOUT_SECONDS,
)
SESSION_PROFILE_SIGNING_SECRET = (
    os.environ.get("SESSION_PROFILE_SIGNING_SECRET", "").strip() or WORKER_TOKEN
)


def write_private_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def valid_wecom_callback_config(token, encoding_aes_key):
    if not re.fullmatch(r"[A-Za-z0-9]{3,32}", token or ""):
        return False
    if not re.fullmatch(r"[A-Za-z0-9+/_-]{43}", encoding_aes_key or ""):
        return False
    try:
        return len(base64.b64decode(encoding_aes_key + "=", altchars=b"-_", validate=True)) == 32
    except Exception:
        return False


def load_wecom_callback_config():
    env_token = os.environ.get("WECOM_CALLBACK_TOKEN", "").strip()
    env_aes_key = os.environ.get("WECOM_CALLBACK_AES_KEY", "").strip()
    if env_token or env_aes_key:
        if not valid_wecom_callback_config(env_token, env_aes_key):
            raise RuntimeError("WECOM_CALLBACK_TOKEN 或 WECOM_CALLBACK_AES_KEY 格式不正确")
        return env_token, env_aes_key

    if WECOM_CALLBACK_CONFIG_FILE.exists():
        try:
            saved = json.loads(WECOM_CALLBACK_CONFIG_FILE.read_text(encoding="utf-8"))
            token = str(saved.get("token") or "").strip()
            aes_key = str(saved.get("encoding_aes_key") or "").strip()
        except Exception as exc:
            raise RuntimeError("企业微信回调配置文件无法读取") from exc
        if not valid_wecom_callback_config(token, aes_key):
            raise RuntimeError("企业微信回调配置文件已损坏，拒绝自动更换密钥")
        return token, aes_key

    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    token = "".join(secrets.choice(alphabet) for _ in range(24))
    while True:
        aes_key = base64.b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")
        if aes_key.isalnum():
            break
    write_private_text(
        WECOM_CALLBACK_CONFIG_FILE,
        json.dumps(
            {"token": token, "encoding_aes_key": aes_key},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )
    return token, aes_key


def load_serverchan_proxy_key():
    env_key = os.environ.get("SERVERCHAN_PROXY_KEY", "").strip()
    if env_key:
        if not re.fullmatch(r"[A-Za-z0-9_-]{20,96}", env_key):
            raise RuntimeError("SERVERCHAN_PROXY_KEY 格式不正确")
        return env_key
    if SERVERCHAN_PROXY_KEY_FILE.exists():
        saved = SERVERCHAN_PROXY_KEY_FILE.read_text(encoding="utf-8").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{20,96}", saved):
            raise RuntimeError("Server酱代理密钥文件已损坏，拒绝自动更换密钥")
        return saved
    key = secrets.token_urlsafe(32)
    write_private_text(SERVERCHAN_PROXY_KEY_FILE, key + "\n")
    return key


WECOM_CALLBACK_TOKEN, WECOM_CALLBACK_AES_KEY = load_wecom_callback_config()
SERVERCHAN_PROXY_KEY = load_serverchan_proxy_key()


def serverchan_setup_payload():
    return {
        "ok": True,
        "callback_url": f"{SERVERCHAN_PUBLIC_BASE_URL}/wecom/callback",
        "callback_token": WECOM_CALLBACK_TOKEN,
        "callback_encoding_aes_key": WECOM_CALLBACK_AES_KEY,
        "trusted_ip": SERVERCHAN_TRUSTED_IP,
        "proxy_url": f"{SERVERCHAN_PUBLIC_BASE_URL}/serverchan/{SERVERCHAN_PROXY_KEY}",
        "serverchan_send_url_example": "https://sctapi.ftqq.com/<SENDKEY>.send",
    }


def wecom_signature(token, timestamp, nonce, encrypted):
    parts = sorted([str(token), str(timestamp), str(nonce), str(encrypted)])
    return hashlib.sha1("".join(parts).encode("utf-8")).hexdigest()


def verify_wecom_signature(signature, timestamp, nonce, encrypted):
    expected = wecom_signature(WECOM_CALLBACK_TOKEN, timestamp, nonce, encrypted)
    return bool(signature) and secrets.compare_digest(str(signature), expected)


def aes_cbc_decrypt(ciphertext, key, iv):
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        return decryptor.update(ciphertext) + decryptor.finalize()
    except ImportError:
        try:
            completed = subprocess.run(
                [
                    "openssl",
                    "enc",
                    "-d",
                    "-aes-256-cbc",
                    "-K",
                    key.hex(),
                    "-iv",
                    iv.hex(),
                    "-nopad",
                    "-nosalt",
                ],
                input=ciphertext,
                capture_output=True,
                check=False,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError("服务器缺少企业微信回调解密组件") from exc
        if completed.returncode != 0:
            raise ValueError("企业微信回调内容解密失败")
        return completed.stdout


def decrypt_wecom_message(encrypted):
    try:
        key = base64.b64decode(WECOM_CALLBACK_AES_KEY + "=", altchars=b"-_", validate=True)
        ciphertext = base64.b64decode(str(encrypted))
    except Exception as exc:
        raise ValueError("企业微信回调内容不是有效的 Base64") from exc
    if len(key) != 32 or not ciphertext or len(ciphertext) % 16:
        raise ValueError("企业微信回调加密数据长度不正确")

    plaintext = aes_cbc_decrypt(ciphertext, key, key[:16])
    if not plaintext:
        raise ValueError("企业微信回调内容为空")
    padding = plaintext[-1]
    if padding < 1 or padding > 32 or plaintext[-padding:] != bytes([padding]) * padding:
        raise ValueError("企业微信回调填充校验失败")
    plaintext = plaintext[:-padding]
    if len(plaintext) < 20:
        raise ValueError("企业微信回调内容长度不足")

    message_length = struct.unpack("!I", plaintext[16:20])[0]
    message_end = 20 + message_length
    if message_end > len(plaintext):
        raise ValueError("企业微信回调消息长度不正确")
    message = plaintext[20:message_end].decode("utf-8")
    receive_id = plaintext[message_end:].decode("utf-8", errors="replace")
    return message, receive_id


def parse_upstream_json(raw):
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return {
            "errcode": -1,
            "errmsg": "Server酱代理收到无法识别的企业微信响应",
        }


def request_wecom_upstream(method, api_path, query, body, content_type):
    clean_path = str(api_path or "").strip().lstrip("/")
    if not clean_path or ".." in clean_path or "\\" in clean_path or "://" in clean_path:
        return 400, {"errcode": -1, "errmsg": "invalid proxy path"}
    encoded_path = urllib.parse.quote(clean_path, safe="/-_.")
    target = f"{WECOM_API_BASE_URL}/{encoded_path}"
    if query:
        target += "?" + str(query)
    headers = {
        "Accept": "application/json",
        "Content-Type": content_type or "application/json; charset=utf-8",
        "User-Agent": "RechargeServerchanProxy/1.0",
    }
    upstream_request = urllib.request.Request(
        target,
        data=body if method.upper() != "GET" else None,
        method=method.upper(),
        headers=headers,
    )
    try:
        with urllib.request.urlopen(upstream_request, timeout=20) as response:
            return int(response.status), parse_upstream_json(response.read())
    except urllib.error.HTTPError as exc:
        return int(exc.code), parse_upstream_json(exc.read())
    except (urllib.error.URLError, TimeoutError) as exc:
        return 502, {
            "errcode": -1,
            "errmsg": f"Server酱代理无法连接企业微信：{getattr(exc, 'reason', exc)}",
        }


def _valid_control_internal_token(token):
    return bool(
        token
        and token.isascii()
        and 32 <= len(token) <= 512
        and not any(ord(character) < 33 or ord(character) > 126 for character in token)
    )


def _parse_control_admin_token_line(raw_line):
    if type(raw_line) is not bytes or not raw_line.startswith(
        CONTROL_ADMIN_TOKEN_PREFIX
    ):
        return None
    if b"\x00" in raw_line:
        return None
    try:
        line = raw_line.decode("utf-8", errors="strict").rstrip("\r\n")
    except UnicodeDecodeError:
        return None
    value = line[len(CONTROL_ADMIN_TOKEN_PREFIX) :].strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1]
    return value if _valid_control_internal_token(value) else None


def _scan_control_admin_token(stream):
    token = None
    matches = 0
    while True:
        raw_line = stream.readline(CONTROL_ENV_MAX_LINE_BYTES + 1)
        if not raw_line:
            break
        if type(raw_line) is not bytes or len(raw_line) > CONTROL_ENV_MAX_LINE_BYTES:
            return None
        if b"\x00" in raw_line:
            return None
        if not raw_line.startswith(CONTROL_ADMIN_TOKEN_PREFIX):
            continue
        matches += 1
        if matches != 1:
            return None
        token = _parse_control_admin_token_line(raw_line)
        if token is None:
            return None
    return token if matches == 1 else None


def _control_internal_token_from_file(path=CONTROL_ENV_FILE):
    try:
        if os.name != "posix" or os.geteuid() != 0 or path.is_symlink():
            return None
        import grp

        expected_group_id = grp.getgrnam(CONTROL_ENV_EXPECTED_GROUP).gr_gid
        descriptor = os.open(
            path,
            os.O_RDONLY | (os.O_NOFOLLOW if hasattr(os, "O_NOFOLLOW") else 0),
        )
        try:
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != 0
                or metadata.st_gid != expected_group_id
                or stat.S_IMODE(metadata.st_mode) != 0o640
                or metadata.st_size <= 0
                or metadata.st_size > CONTROL_ENV_MAX_BYTES
            ):
                return None
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                return _scan_control_admin_token(stream)
        finally:
            os.close(descriptor)
    except (OSError, KeyError):
        return None


def _control_internal_token():
    token = os.environ.get("CONTROL_INTERNAL_TOKEN", "").strip()
    if not token:
        token = _control_internal_token_from_file()
    if (
        not _valid_control_internal_token(token)
    ):
        return None
    return token


def _control_internal_request(route, payload=None):
    token = _control_internal_token()
    if token is None:
        return 503, {
            "ok": False,
            "closed": True,
            "message": SYSTEM_MAINTENANCE_MESSAGE,
        }
    if route not in {"status", "precheck", "preview", "submit", "query"}:
        raise ValueError("invalid internal customer route")
    method = "GET" if route == "status" else "POST"
    if method == "GET":
        if payload is not None:
            raise ValueError("GET internal request cannot contain a payload")
        body = None
    else:
        if type(payload) is not dict:
            raise ValueError("POST internal request requires an object")
        body = json.dumps(
            payload,
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    request = urllib.request.Request(
        f"{CONTROL_INTERNAL_BASE_URL}/{route}",
        data=body,
        method=method,
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "RechargeCustomerFacade/1.0",
        },
    )
    try:
        with urllib.request.urlopen(
            request, timeout=CONTROL_INTERNAL_TIMEOUT_SECONDS
        ) as response:
            status = int(response.status)
            raw = response.read(CONTROL_INTERNAL_MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as error:
        status = int(error.code)
        raw = error.read(CONTROL_INTERNAL_MAX_RESPONSE_BYTES + 1)
    except (urllib.error.URLError, TimeoutError, socket.timeout, OSError):
        return 503, {
            "ok": False,
            "closed": True,
            "message": SYSTEM_MAINTENANCE_MESSAGE,
        }
    if len(raw) > CONTROL_INTERNAL_MAX_RESPONSE_BYTES:
        return 503, {
            "ok": False,
            "closed": True,
            "message": SYSTEM_MAINTENANCE_MESSAGE,
        }
    try:
        document = json.loads(raw.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return 503, {
            "ok": False,
            "closed": True,
            "message": SYSTEM_MAINTENANCE_MESSAGE,
        }
    if type(document) is not dict:
        return 503, {
            "ok": False,
            "closed": True,
            "message": SYSTEM_MAINTENANCE_MESSAGE,
        }
    return status, document


def _internal_json_response(status, document):
    public_status = status if status in {200, 400, 401, 404, 409, 413, 503} else 503
    if public_status == 401:
        public_status = 503
        document = {
            "ok": False,
            "closed": True,
            "message": SYSTEM_MAINTENANCE_MESSAGE,
        }
    return JSONResponse(document, status_code=public_status)


def conn():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.execute(
        "create table if not exists cdks("
        "code text primary key,"
        "status text default 'unused',"
        "created_at text,"
        "used_at text,"
        "issued_to text default '',"
        "issue_note text default '',"
        "issued_at text,"
        "issue_updated_at text,"
        "updated_at text)"
    )
    c.execute(
        "create table if not exists orders("
        "id integer primary key autoincrement,"
        "code text,"
        "account text,"
        "email text,"
        "data_type text,"
        "status text,"
        "result_message text,"
        "customer_name text default '',"
        "account_plan text default '',"
        "subscription_status text default 'pending',"
        "subscription_succeeded_at text,"
        "renewal_cancel_status text default 'not_started',"
        "renewal_cancelled_at text,"
        "renewal_cancel_message text default '',"
        "created_at text,"
        "updated_at text)"
    )
    c.execute(
        "create table if not exists service_settings("
        "id integer primary key check(id=1),"
        "submissions_enabled integer default 0,"
        "closed_message text default '当前暂停接单，请稍后再试',"
        "updated_at text)"
    )
    c.execute(
        "insert or ignore into service_settings(id,submissions_enabled,closed_message,updated_at) "
        "values(1,0,?,?)",
        ("当前暂停接单，请稍后再试", now()),
    )
    for table, col, ddl in [
        ("cdks", "used_at", "alter table cdks add column used_at text"),
        ("cdks", "issued_to", "alter table cdks add column issued_to text default ''"),
        ("cdks", "issue_note", "alter table cdks add column issue_note text default ''"),
        ("cdks", "issued_at", "alter table cdks add column issued_at text"),
        ("cdks", "issue_updated_at", "alter table cdks add column issue_updated_at text"),
        ("cdks", "updated_at", "alter table cdks add column updated_at text"),
        ("orders", "email", "alter table orders add column email text"),
        ("orders", "data_type", "alter table orders add column data_type text"),
        ("orders", "result_message", "alter table orders add column result_message text"),
        ("orders", "customer_name", "alter table orders add column customer_name text default ''"),
        ("orders", "account_plan", "alter table orders add column account_plan text default ''"),
        ("orders", "verified_email", "alter table orders add column verified_email text default ''"),
        (
            "orders",
            "account_profile_error",
            "alter table orders add column account_profile_error text default ''",
        ),
        ("orders", "subscription_status", "alter table orders add column subscription_status text default 'pending'"),
        ("orders", "subscription_succeeded_at", "alter table orders add column subscription_succeeded_at text"),
        ("orders", "renewal_cancel_status", "alter table orders add column renewal_cancel_status text default 'not_started'"),
        ("orders", "renewal_cancelled_at", "alter table orders add column renewal_cancelled_at text"),
        ("orders", "renewal_cancel_message", "alter table orders add column renewal_cancel_message text default ''"),
        ("orders", "updated_at", "alter table orders add column updated_at text"),
        ("orders", "lease_token", "alter table orders add column lease_token text"),
        ("orders", "lease_expires_at", "alter table orders add column lease_expires_at text"),
        ("orders", "worker_id", "alter table orders add column worker_id text"),
        ("orders", "stage", "alter table orders add column stage text default 'queued'"),
        ("orders", "stage_message", "alter table orders add column stage_message text default ''"),
        ("orders", "stage_updated_at", "alter table orders add column stage_updated_at text"),
        ("orders", "attempt_count", "alter table orders add column attempt_count integer default 0"),
        ("orders", "completed_at", "alter table orders add column completed_at text"),
        ("orders", "account_purged_at", "alter table orders add column account_purged_at text"),
        ("orders", "result_source", "alter table orders add column result_source text default ''"),
        ("orders", "result_conflict", "alter table orders add column result_conflict text default ''"),
        ("orders", "result_conflict_at", "alter table orders add column result_conflict_at text"),
        ("orders", "remote_claimed_at", "alter table orders add column remote_claimed_at text"),
        ("orders", "manual_closed_at", "alter table orders add column manual_closed_at text"),
        ("service_settings", "worker_last_seen_at", "alter table service_settings add column worker_last_seen_at text"),
        ("service_settings", "worker_id", "alter table service_settings add column worker_id text"),
        ("service_settings", "worker_status", "alter table service_settings add column worker_status text default 'offline'"),
        (
            "service_settings",
            "worker_timeout_seconds",
            f"alter table service_settings add column worker_timeout_seconds integer default {WORKER_HEARTBEAT_TIMEOUT_SECONDS}",
        ),
        (
            "service_settings",
            "require_worker_online",
            "alter table service_settings add column require_worker_online integer default 1",
        ),
        (
            "service_settings",
            "account_retention_days",
            f"alter table service_settings add column account_retention_days integer default {ORDER_ACCOUNT_RETENTION_DAYS}",
        ),
        (
            "service_settings",
            "remote_dispatch_enabled",
            "alter table service_settings add column remote_dispatch_enabled integer default 0",
        ),
        (
            "service_settings",
            "remote_dispatch_faulted",
            "alter table service_settings add column remote_dispatch_faulted integer default 0",
        ),
        (
            "service_settings",
            "remote_dispatch_message",
            "alter table service_settings add column remote_dispatch_message text default '美国 Chrome 派单已关闭'",
        ),
        (
            "service_settings",
            "remote_dispatch_updated_at",
            "alter table service_settings add column remote_dispatch_updated_at text",
        ),
        (
            "service_settings",
            "remote_protocol_version",
            "alter table service_settings add column remote_protocol_version text default ''",
        ),
    ]:
        cols = [r["name"] for r in c.execute(f"pragma table_info({table})")]
        if col not in cols:
            c.execute(ddl)
    c.execute(
        "update orders set stage=case when status='submitted' then 'queued' "
        "when status='processing' then 'processing' when status='manual_required' then 'manual_required' "
        "when status in ('success','failed') then status else coalesce(stage,'queued') end "
        "where stage is null or stage=''"
    )
    c.execute(
        "update orders set completed_at=coalesce(updated_at,created_at) "
        "where status in ('success','failed') and completed_at is null"
    )
    c.execute(
        "update orders set subscription_status='success',"
        "subscription_succeeded_at=coalesce(subscription_succeeded_at,completed_at,updated_at,created_at) "
        "where status='success' and coalesce(subscription_status,'pending')<>'success'"
    )
    c.execute(
        "create table if not exists workers("
        "worker_id text primary key,"
        "browser_type text not null,"
        "display_id text default '',"
        "status text default 'offline',"
        "runtime_state text default 'idle',"
        "current_order_id integer,"
        "current_stage text default '',"
        "needs_manual integer default 0,"
        "last_seen_at text,"
        "heartbeat_timeout_seconds integer default 90,"
        "created_at text,"
        "updated_at text)"
    )
    c.execute(
        "create table if not exists remote_worker_result_audit("
        "id integer primary key autoincrement,"
        "order_id integer not null,"
        "worker_id text not null,"
        "reported_status text not null,"
        "existing_status text default '',"
        "decision text not null,"
        "message text default '',"
        "created_at text not null)"
    )
    c.execute(
        "create index if not exists idx_remote_worker_result_audit_order "
        "on remote_worker_result_audit(order_id,id)"
    )
    migration_timestamp = now()
    c.execute(
        "update orders set status='manual_required',result_message=?,"
        "result_source='single_chrome_migration',stage='manual_required',"
        "stage_message=?,stage_updated_at=?,lease_token=null,lease_expires_at=null,"
        "account='',account_purged_at=coalesce(account_purged_at,?),updated_at=? "
        "where status='processing' and remote_claimed_at is null",
        (
            "旧派单协议中的处理中订单已停止，请人工核对",
            "旧派单协议中的处理中订单已停止，请人工核对",
            migration_timestamp,
            migration_timestamp,
            migration_timestamp,
        ),
    )
    c.execute(
        "update cdks set status='manual_required',updated_at=? where code in "
        "(select code from orders where status='manual_required' "
        "and result_source='single_chrome_migration')",
        (migration_timestamp,),
    )
    c.execute(
        "update workers set status='offline',runtime_state='idle',current_order_id=null,"
        "current_stage='',needs_manual=0,updated_at=? "
        "where worker_id<>? or browser_type<>? or coalesce(display_id,'')<>?",
        (now(), PRODUCTION_WORKER_ID, PRODUCTION_BROWSER_TYPE, PRODUCTION_DISPLAY_ID),
    )
    c.execute(
        "update workers set heartbeat_timeout_seconds=? where worker_id=? and browser_type=? "
        "and coalesce(display_id,'')=?",
        (
            WORKER_HEARTBEAT_TIMEOUT_SECONDS,
            PRODUCTION_WORKER_ID,
            PRODUCTION_BROWSER_TYPE,
            PRODUCTION_DISPLAY_ID,
        ),
    )
    # Existing databases may contain open gates or stale worker state from the
    # retired protocol. Each protocol upgrade is applied once and fail-closed.
    c.execute(
        "update service_settings set submissions_enabled=0,remote_dispatch_enabled=0,"
        "remote_dispatch_faulted=0,remote_dispatch_message='美国 Chrome 派单默认关闭',"
        "remote_protocol_version='single_chrome_v1',worker_timeout_seconds=?,"
        "require_worker_online=1,closed_message='当前暂停接单，请稍后再试',updated_at=? "
        "where coalesce(remote_protocol_version,'')<>'single_chrome_v1'",
        (WORKER_HEARTBEAT_TIMEOUT_SECONDS, now()),
    )
    c.commit()
    return c


def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def future_time(seconds):
    return (datetime.datetime.now() + datetime.timedelta(seconds=int(seconds))).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def parse_db_time(value):
    try:
        return datetime.datetime.strptime(str(value or ""), "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def worker_is_online(row):
    if not row or str(row["worker_status"] or "offline") != "online":
        return False
    seen_at = parse_db_time(row["worker_last_seen_at"])
    if not seen_at:
        return False
    return (
        datetime.datetime.now() - seen_at
    ).total_seconds() <= WORKER_HEARTBEAT_TIMEOUT_SECONDS


def registered_worker_is_online(row):
    if not row or str(row["status"] or "offline") != "online":
        return False
    seen_at = parse_db_time(row["last_seen_at"])
    if not seen_at:
        return False
    return (
        datetime.datetime.now() - seen_at
    ).total_seconds() <= WORKER_HEARTBEAT_TIMEOUT_SECONDS


def worker_payload(row):
    online = registered_worker_is_online(row)
    processing = bool(row["current_order_id"]) and str(row["runtime_state"] or "") == "busy"
    state = "processing" if online and processing else ("online" if online else "offline")
    return {
        "worker_id": row["worker_id"],
        "online": online,
        "status": state,
        "state": state,
        "current_order_id": row["current_order_id"],
        "last_seen_at": row["last_seen_at"] or "",
    }


def sync_worker_for_order(c, order, runtime_state, stage="", needs_manual=False):
    worker_id = str(order["worker_id"] or "").strip() if order else ""
    if not worker_id:
        return
    current_order_id = order["id"] if runtime_state in {"busy", "manual_required"} else None
    c.execute(
        "update workers set runtime_state=?,current_order_id=?,current_stage=?,needs_manual=?,"
        "updated_at=? where worker_id=?",
        (
            runtime_state,
            current_order_id,
            str(stage or "")[:80],
            1 if needs_manual else 0,
            now(),
            worker_id,
        ),
    )


def remote_identity_error(data):
    if data.get("worker_id") != PRODUCTION_WORKER_ID:
        return "worker_id 不属于获准的美国 Chrome 工作机"
    if data.get("browser_type") != PRODUCTION_BROWSER_TYPE:
        return "仅允许固定 Chrome 工作机，Edge 派单已永久关闭"
    if data.get("display_id") != PRODUCTION_DISPLAY_ID:
        return "display_id 必须是固定可视会话 :101"
    return ""


def legacy_remote_mutation_conflict(order):
    if not order or not order["remote_claimed_at"]:
        return None
    return JSONResponse(
        {
            "ok": False,
            "message": "美国 Chrome 已接收的订单禁止使用旧租约、阶段、资料或释放接口",
        },
        status_code=409,
    )


def remote_dispatch_payload(row):
    return {
        "enabled": bool(row["remote_dispatch_enabled"]) if row else False,
        "faulted": bool(row["remote_dispatch_faulted"]) if row else False,
        "message": (row["remote_dispatch_message"] or "美国 Chrome 派单已关闭")
        if row
        else "美国 Chrome 派单已关闭",
        "updated_at": row["remote_dispatch_updated_at"] or "" if row else "",
    }


def record_remote_result_audit(
    c,
    order_id,
    reported_status,
    existing_status,
    decision,
    message="",
):
    c.execute(
        "insert into remote_worker_result_audit("
        "order_id,worker_id,reported_status,existing_status,decision,message,created_at) "
        "values(?,?,?,?,?,?,?)",
        (
            int(order_id),
            PRODUCTION_WORKER_ID,
            str(reported_status or "")[:40],
            str(existing_status or "")[:40],
            str(decision or "")[:80],
            str(message or "")[:500],
            now(),
        ),
    )


def run_order_maintenance(c):
    """Latch stale remote work closed and purge secrets from non-active orders."""
    t = now()
    timed_out_count = 0
    worker = c.execute(
        "select * from workers where worker_id=?",
        (PRODUCTION_WORKER_ID,),
    ).fetchone()
    active = c.execute(
        "select * from orders where worker_id=? and remote_claimed_at is not null "
        "and status='processing' order by id limit 1",
        (PRODUCTION_WORKER_ID,),
    ).fetchone()
    seen_at = parse_db_time(worker["last_seen_at"]) if worker else None
    heartbeat_expired = bool(
        not seen_at
        or (
            datetime.datetime.now() - seen_at
        ).total_seconds() > WORKER_HEARTBEAT_TIMEOUT_SECONDS
    )
    stale = bool(
        (worker and str(worker["status"] or "offline") == "online" and heartbeat_expired)
        or (active and (not worker or str(worker["status"] or "offline") != "online" or heartbeat_expired))
    )
    if stale:
        timed_out_count = 1
        current_order_id = active["id"] if active else None
        c.execute(
            "update workers set status='offline',runtime_state=?,current_order_id=?,"
            "current_stage='',needs_manual=?,updated_at=? where worker_id=?",
            (
                "manual_required" if active else "idle",
                current_order_id,
                1 if active else 0,
                t,
                PRODUCTION_WORKER_ID,
            ),
        )
        c.execute(
            "update service_settings set submissions_enabled=0,closed_message=?,"
            "remote_dispatch_enabled=0,remote_dispatch_faulted=1,"
            "remote_dispatch_message=?,remote_dispatch_updated_at=?,"
            "worker_status='offline',updated_at=? where id=1",
            (
                REMOTE_HEARTBEAT_TIMEOUT_MESSAGE,
                REMOTE_HEARTBEAT_TIMEOUT_MESSAGE,
                t,
                t,
            ),
        )
        if active:
            c.execute(
                "update orders set status='manual_required',result_message=?,"
                "result_source='heartbeat_timeout',stage='manual_required',"
                "stage_message=?,stage_updated_at=?,lease_token=null,lease_expires_at=null,"
                "subscription_status=case when subscription_succeeded_at is null "
                "then 'error' else subscription_status end,updated_at=? "
                "where id=? and status='processing'",
                (
                    REMOTE_HEARTBEAT_TIMEOUT_MESSAGE,
                    REMOTE_HEARTBEAT_TIMEOUT_MESSAGE,
                    t,
                    t,
                    active["id"],
                ),
            )
            c.execute(
                "update cdks set status='manual_required',updated_at=? where code=?",
                (t, active["code"]),
            )

    # The account column contains the submitted Session JSON. Once automation
    # reaches any terminal state it must no longer remain in the database.
    # Account name, verified email and plan are stored in separate summary
    # columns, so customer/admin status pages do not need the raw Session.
    c.execute(
        "update orders set account='',account_purged_at=coalesce(account_purged_at,?),"
        "completed_at=case when status in ('success','failed') "
        "then coalesce(completed_at,updated_at,created_at,?) else completed_at end,"
        "updated_at=updated_at "
        "where status in ('success','failed','manual_required') and account<>''",
        (t, t),
    )
    return timed_out_count


def make_cdk_code():
    while True:
        body = "".join(secrets.choice(CDK_ALPHABET) for _ in range(CDK_BODY_LENGTH))
        if any(ch.isalpha() for ch in body) and any(ch.isdigit() for ch in body):
            return CDK_PREFIX + body


def parse_cdk_generate_count(value):
    try:
        count = int(value)
    except Exception:
        return 0, "生成数量必须是整数"
    if count <= 0:
        return 0, "生成数量必须大于 0"
    if count > 5000:
        return 0, "单次最多生成 5000 个 CDK"
    return count, ""


def validate_cdk(code: str):
    code = (code or "").strip()
    if not code:
        return False, "请输入 CDK"
    if len(code) != 21:
        return False, "CDK 格式出错：必须是 21 位字符"
    if not code.startswith("SS"):
        return False, "CDK 格式出错：必须以 SS 开头"
    body = code[2:]
    if not re.fullmatch(r"[A-Z0-9]{19}", body):
        return False, "CDK 格式出错：SS 后面只能包含数字和大写字母"
    if not re.search(r"[A-Z]", body):
        return False, "CDK 格式出错：CDK 中必须包含大写字母"
    if not re.search(r"\d", body):
        return False, "CDK 格式出错：CDK 中必须包含数字"
    return True, ""


def validate_customer_data(text: str):
    text = (text or "").strip()
    if not text:
        return False, "备注/客户数据格式出错：请粘贴完整客户数据", "", ""

    compact = re.sub(r"\s+", "", text)
    required_start = '{"WARNING_BANNER":"!!!!!!!!!!!!!!!!!!!!'
    required_end = '{"light_account":{"fetched":false}}}'

    if not compact.startswith(required_start):
        return False, '备注/客户数据格式出错：开头必须是 {"WARNING_BANNER":"!!!!!!!!!!!!!!!!!!!!', "", ""

    missing = []
    for key in ["id", "email", "idp"]:
        if f'"{key}"' not in text:
            missing.append(f'"{key}"')
    if missing:
        return False, "备注/客户数据格式出错：缺少字段 " + "、".join(missing), "", ""

    if not compact.endswith(required_end):
        return False, '备注/客户数据格式出错：结尾必须包含 {"light_account":{"fetched":false}}}', "", ""

    email_match = re.search(r'"email"\s*:\s*"([^"]+)"', text)
    if not email_match or "@" not in email_match.group(1):
        return False, '备注/客户数据格式出错："email" 字段不存在或邮箱格式不正确', "", ""

    try:
        json.loads(text)
    except Exception:
        return False, "备注/客户数据格式出错：整体内容不是合法 JSON，请检查是否少了逗号、引号或括号", "", ""

    return True, "", "客户 JSON", email_match.group(1).strip()


def customer_account_preview(text: str):
    try:
        payload = json.loads(text or "")
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
    account = payload.get("account") if isinstance(payload.get("account"), dict) else {}
    subscription = (
        payload.get("subscription")
        if isinstance(payload.get("subscription"), dict)
        else {}
    )

    def first_text(*values):
        for value in values:
            if isinstance(value, (str, int, float)):
                compact = str(value).strip()
                if compact:
                    return compact
        return ""

    email = first_text(user.get("email"), payload.get("email"), account.get("email"))
    if not email:
        email_match = re.search(r'"email"\s*:\s*"([^"]+)"', text or "")
        email = email_match.group(1).strip() if email_match else ""

    name = first_text(
        user.get("name"),
        payload.get("name"),
        account.get("name"),
        user.get("username"),
        payload.get("username"),
    )
    if not name:
        name = email

    raw_plan = first_text(
        account.get("plan_type"),
        account.get("planType"),
        account.get("plan"),
        account.get("subscription_plan"),
        account.get("subscriptionPlan"),
        subscription.get("plan"),
        subscription.get("plan_type"),
        subscription.get("planType"),
        user.get("plan_type"),
        user.get("planType"),
        payload.get("plan_type"),
        payload.get("planType"),
    )
    normalized_plan = raw_plan.lower().replace("_", " ").replace("-", " ").strip()
    plan_labels = {
        "free": "免费版",
        "chatgpt free": "免费版",
        "go": "ChatGPT Go",
        "chatgpt go": "ChatGPT Go",
        "plus": "ChatGPT Plus",
        "chatgpt plus": "ChatGPT Plus",
        "pro": "ChatGPT Pro",
        "chatgpt pro": "ChatGPT Pro",
        "team": "ChatGPT Team",
        "business": "ChatGPT Business",
        "chatgpt business": "ChatGPT Business",
        "enterprise": "ChatGPT Enterprise",
    }
    plan = plan_labels.get(normalized_plan, raw_plan)
    if not plan:
        active = first_text(
            account.get("has_active_subscription"),
            account.get("hasActiveSubscription"),
            subscription.get("active"),
        ).lower()
        if active in {"true", "1", "yes"}:
            plan = "已有有效订阅"
    if not plan:
        plan = "未识别，请人工核对"

    return {
        "account_name": name or "未提供名称",
        "email": email,
        "account_plan": plan,
    }


def session_payload_fingerprint(text):
    return hashlib.sha256((text or "").strip().encode("utf-8")).hexdigest()


def _urlsafe_encode(value):
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _urlsafe_decode(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def make_session_profile_proof(session_text, profile):
    now_timestamp = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
    public_profile = {
        "account_name": str(profile.get("account_name") or "未识别")[:200],
        "email": str(profile.get("email") or "未识别")[:320],
        "account_plan": str(profile.get("account_plan") or "未识别")[:120],
    }
    payload = {
        "v": 1,
        "iat": now_timestamp,
        "exp": now_timestamp + SESSION_PROFILE_PROOF_TTL_SECONDS,
        "session_sha256": session_payload_fingerprint(session_text),
        "profile": public_profile,
    }
    encoded_payload = _urlsafe_encode(
        json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    )
    signature = hmac.new(
        SESSION_PROFILE_SIGNING_SECRET.encode("utf-8"),
        encoded_payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return encoded_payload + "." + _urlsafe_encode(signature)


def verify_session_profile_proof(session_text, proof):
    try:
        encoded_payload, encoded_signature = str(proof or "").split(".", 1)
        provided_signature = _urlsafe_decode(encoded_signature)
        expected_signature = hmac.new(
            SESSION_PROFILE_SIGNING_SECRET.encode("utf-8"),
            encoded_payload.encode("ascii"),
            hashlib.sha256,
        ).digest()
        if not secrets.compare_digest(provided_signature, expected_signature):
            raise ValueError("signature mismatch")
        payload = json.loads(_urlsafe_decode(encoded_payload).decode("utf-8"))
        now_timestamp = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
        if int(payload.get("v") or 0) != 1:
            raise ValueError("unsupported proof version")
        if int(payload.get("exp") or 0) < now_timestamp:
            raise ValueError("proof expired")
        if payload.get("session_sha256") != session_payload_fingerprint(session_text):
            raise ValueError("session mismatch")
        profile = payload.get("profile")
        if not isinstance(profile, dict):
            raise ValueError("profile missing")
        return {
            "account_name": str(profile.get("account_name") or "未识别")[:200],
            "email": str(profile.get("email") or "未识别")[:320],
            "account_plan": str(profile.get("account_plan") or "未识别")[:120],
        }
    except (
        ValueError,
        TypeError,
        KeyError,
        binascii.Error,
        json.JSONDecodeError,
        UnicodeDecodeError,
    ):
        raise ValueError("invalid session profile proof") from None


def customer_order_projection(order):
    if not order:
        return {
            "status": "unsubmitted",
            "status_label": "未提交",
            "message": "",
            "completed_at": "",
        }

    subscription_succeeded = (
        bool(order["subscription_succeeded_at"])
        or str(order["subscription_status"] or "") == "success"
        or order["status"] == "success"
    )
    if subscription_succeeded:
        return {
            "status": "success",
            "status_label": "充值成功",
            "message": CUSTOMER_SUCCESS_MESSAGE,
            "completed_at": order["subscription_succeeded_at"] or order["completed_at"] or "",
        }
    if order["status"] in ("submitted", "processing"):
        return {
            "status": "processing",
            "status_label": "订单正在处理",
            "message": CUSTOMER_PROCESSING_MESSAGE,
            "completed_at": "",
        }
    return {
        "status": "failed",
        "status_label": "订单错误，请联系人工",
        "message": CUSTOMER_ERROR_MESSAGE,
        "completed_at": "",
    }


def status_payload(row, order=None):
    internal_status = row["status"]
    public_status = "unused" if internal_status == "unused" else "submitted"
    projection = customer_order_projection(order)
    payload = {
        "ok": True,
        "code": row["code"],
        "status": public_status,
        "status_label": "未使用" if public_status == "unused" else "已提交",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "submitted_at": "",
        "processing_status": projection["status"],
        "processing_status_label": projection["status_label"],
        "result_message": projection["message"],
        "email": "",
        "account_name": "",
        "account_plan": "",
        "completed_at": projection["completed_at"],
    }
    if order:
        preview = customer_account_preview(order["account"] or "")
        payload.update(
            {
                "submitted_at": order["created_at"],
                "email": order["email"] or "",
                "account_name": order["customer_name"] or preview["account_name"],
                "account_plan": order["account_plan"] or preview["account_plan"],
            }
        )
    return payload


def worker_authorized(request: Request):
    auth = request.headers.get("authorization", "")
    token = request.headers.get("x-worker-token", "")
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    return bool(token) and secrets.compare_digest(token, WORKER_TOKEN)


def unauthorized_response():
    return JSONResponse({"ok": False, "message": "本地脚本接口密钥错误或缺失"}, status_code=401)


def active_order_row(c):
    return c.execute(
        "select id,status from orders where status in (?,?,?) order by id limit 1",
        tuple(sorted(ACTIVE_ORDER_STATUSES)),
    ).fetchone()


def current_submission_gate(c):
    row = c.execute("select * from service_settings where id=1").fetchone()
    requested_enabled = bool(row["submissions_enabled"]) if row else False
    registered_workers = c.execute(
        "select * from workers where worker_id=? and browser_type=? and display_id=?",
        (PRODUCTION_WORKER_ID, PRODUCTION_BROWSER_TYPE, PRODUCTION_DISPLAY_ID),
    ).fetchall()
    online_workers = [
        worker_payload(worker)
        for worker in registered_workers
        if registered_worker_is_online(worker)
    ]
    online = bool(online_workers)
    require_online = bool(row["require_worker_online"]) if row else True
    dispatch = remote_dispatch_payload(row)
    active_order = active_order_row(c)
    enabled = (
        requested_enabled
        and dispatch["enabled"]
        and (online or not require_online)
        and active_order is None
    )
    message = (row["closed_message"] or "当前暂停接单，请稍后再试") if row else "当前暂停接单，请稍后再试"
    if requested_enabled and not dispatch["enabled"]:
        message = dispatch["message"]
    elif requested_enabled and active_order is not None:
        message = SINGLE_ACTIVE_ORDER_MESSAGE
    elif requested_enabled and require_online and not online:
        message = "美国 Chrome 工作机当前不在线，已暂停接收新订单，请稍后再试"
    return {
        "row": row,
        "registered_workers": registered_workers,
        "online_workers": online_workers,
        "online": online,
        "require_online": require_online,
        "dispatch": dispatch,
        "active_order": active_order,
        "requested_enabled": requested_enabled,
        "enabled": enabled,
        "message": message,
    }


def submission_service_payload(c=None):
    owns_connection = c is None
    if owns_connection:
        c = conn()
    try:
        run_order_maintenance(c)
        c.commit()
        gate = current_submission_gate(c)
        row = gate["row"]
        requested_enabled = gate["requested_enabled"]
        registered_workers = gate["registered_workers"]
        online_workers = gate["online_workers"]
        # The service_settings fields remain as a compatibility summary for the
        # existing single-console client. Scheduling uses the per-worker rows.
        online = gate["online"]
        require_online = gate["require_online"]
        dispatch = gate["dispatch"]
        enabled = gate["enabled"]
        message = gate["message"]
        return {
            "ok": True,
            "submissions_enabled": enabled,
            "requested_enabled": requested_enabled,
            "status": "open" if enabled else "closed",
            "message": "当前可以提交 CDK" if enabled else message,
            "updated_at": row["updated_at"] if row else "",
            "worker_online": online,
            "worker_id": row["worker_id"] or "" if row else "",
            "worker_status": row["worker_status"] or "offline" if row else "offline",
            "worker_last_seen_at": row["worker_last_seen_at"] or "" if row else "",
            "online_worker_count": len(online_workers),
            "workers": [worker_payload(worker) for worker in registered_workers],
            "remote_dispatch": dispatch,
            "worker_timeout_seconds": int(
                row["worker_timeout_seconds"] or WORKER_HEARTBEAT_TIMEOUT_SECONDS
            )
            if row
            else WORKER_HEARTBEAT_TIMEOUT_SECONDS,
            "require_worker_online": require_online,
            "account_purge_policy": "terminal_immediate",
            "account_retention_days": int(
                row["account_retention_days"] or ORDER_ACCOUNT_RETENTION_DAYS
            )
            if row
            else ORDER_ACCOUNT_RETENTION_DAYS,
        }
    finally:
        if owns_connection:
            c.close()


def order_payload(order):
    return {
        "order_id": order["id"],
        "code": order["code"],
        "email": order["email"] or "",
        "account": order["account"] or "",
        "status": order["status"],
        "status_label": STATUS_LABELS.get(order["status"], order["status"]),
        "submitted_at": order["created_at"],
        "claimed_at": order["remote_claimed_at"] or "",
        "updated_at": order["updated_at"],
        "result_message": order["result_message"] or "",
        "customer_name": order["customer_name"] or "",
        "account_plan": order["account_plan"] or "",
        "verified_email": order["verified_email"] or "",
        "account_profile_error": order["account_profile_error"] or "",
        "subscription_status": order["subscription_status"] or "pending",
        "subscription_succeeded_at": order["subscription_succeeded_at"] or "",
        "renewal_cancel_status": order["renewal_cancel_status"] or "not_started",
        "renewal_cancelled_at": order["renewal_cancelled_at"] or "",
        "renewal_cancel_message": order["renewal_cancel_message"] or "",
        "lease_token": order["lease_token"] or "",
        "lease_expires_at": order["lease_expires_at"] or "",
        "worker_id": order["worker_id"] or "",
        "stage": order["stage"] or "",
        "stage_message": order["stage_message"] or "",
        "stage_updated_at": order["stage_updated_at"] or "",
        "attempt_count": int(order["attempt_count"] or 0),
    }


def remote_order_payload(order):
    """Return only fields required by the fixed US Chrome worker."""
    return {
        "order_id": order["id"],
        "code": order["code"],
        "account": order["account"] or "",
        "email": order["email"] or "",
        "data_type": order["data_type"] or "",
        "submitted_at": order["created_at"],
    }


def lease_error(order, data, allow_force=False):
    if allow_force and bool(data.get("force")):
        return ""
    expected = str(order["lease_token"] or "")
    supplied = str(data.get("lease_token") or "")
    if not expected:
        return ""
    if not supplied or not secrets.compare_digest(expected, supplied):
        return "订单租约已变化或缺失，请刷新订单后再操作"
    supplied_worker_id = str(data.get("worker_id") or "").strip()
    expected_worker_id = str(order["worker_id"] or "").strip()
    if supplied_worker_id and expected_worker_id and supplied_worker_id != expected_worker_id:
        return "订单已由其他 worker 占用，当前 worker 不得继续操作"
    expires_at = parse_db_time(order["lease_expires_at"])
    if expires_at and expires_at < datetime.datetime.now():
        return "订单租约已经过期，已停止自动操作，请人工核对"
    return ""


def clamp_int(value, default, min_value, max_value):
    try:
        number = int(value)
    except Exception:
        number = default
    return max(min_value, min(max_value, number))


def order_summary_payload(order, include_account=False):
    account = order["account"] or ""
    payload = {
        "order_id": order["id"],
        "code": order["code"],
        "email": order["email"] or "",
        "data_type": order["data_type"] or "",
        "status": order["status"],
        "status_label": STATUS_LABELS.get(order["status"], order["status"]),
        "result_message": order["result_message"] or "",
        "customer_name": order["customer_name"] or "",
        "account_plan": order["account_plan"] or "",
        "verified_email": order["verified_email"] or "",
        "account_profile_error": order["account_profile_error"] or "",
        "subscription_status": order["subscription_status"] or "pending",
        "subscription_succeeded_at": order["subscription_succeeded_at"] or "",
        "renewal_cancel_status": order["renewal_cancel_status"] or "not_started",
        "renewal_cancelled_at": order["renewal_cancelled_at"] or "",
        "renewal_cancel_message": order["renewal_cancel_message"] or "",
        "submitted_at": order["created_at"],
        "updated_at": order["updated_at"],
        "account_length": len(account),
        "account_preview": account[:160],
        "account_purged": bool(order["account_purged_at"]),
        "account_purged_at": order["account_purged_at"] or "",
        "worker_id": order["worker_id"] or "",
        "completed_at": order["completed_at"] or "",
        "result_source": order["result_source"] or "",
        "claimed_at": order["remote_claimed_at"] or "",
        "remote_claimed": bool(order["remote_claimed_at"]),
        "manual_close_allowed": bool(
            not order["remote_claimed_at"]
            or (
                order["status"] == "manual_required"
                and order["result_source"]
                in {"heartbeat_timeout", "remote_worker_manual_review"}
            )
        ),
    }
    if include_account:
        payload["account"] = account
    return payload


def cdk_summary_payload(cdk, latest_order=None):
    issued_at = cdk["issued_at"] or ""
    issued = bool(issued_at)
    issuance_status_label = (
        "已登记发放"
        if issued
        else ("未发放" if cdk["status"] == "unused" else "历史未登记")
    )
    can_delete = cdk["status"] in CDK_DELETE_ALLOWED_STATUSES
    payload = {
        "code": cdk["code"],
        "status": cdk["status"],
        "status_label": STATUS_LABELS.get(cdk["status"], cdk["status"]),
        "created_at": cdk["created_at"],
        "used_at": cdk["used_at"],
        "issued": issued,
        "issuance_status_label": issuance_status_label,
        "issued_to": cdk["issued_to"] or "",
        "issue_note": cdk["issue_note"] or "",
        "issued_at": issued_at,
        "issue_updated_at": cdk["issue_updated_at"] or "",
        "can_delete": can_delete,
        "delete_requires_issue_confirmation": issued and can_delete,
        "delete_block_reason": (
            "" if can_delete else "当前业务状态不允许删除"
        ),
        "updated_at": cdk["updated_at"],
        "latest_order": None,
    }
    if latest_order:
        payload["latest_order"] = order_summary_payload(latest_order, include_account=False)
    return payload


@app.get("/wecom/callback", response_class=HTMLResponse)
async def api_wecom_callback_verify(request: Request):
    signature = request.query_params.get("msg_signature", "")
    timestamp = request.query_params.get("timestamp", "")
    nonce = request.query_params.get("nonce", "")
    encrypted = request.query_params.get("echostr", "")
    if not encrypted:
        return HTMLResponse(
            "WeCom callback endpoint is ready",
            status_code=200,
            media_type="text/plain; charset=utf-8",
        )
    if not verify_wecom_signature(signature, timestamp, nonce, encrypted):
        return HTMLResponse("invalid signature", status_code=403, media_type="text/plain")
    try:
        message, _receive_id = decrypt_wecom_message(encrypted)
    except (ValueError, RuntimeError):
        return HTMLResponse("invalid encrypted payload", status_code=400, media_type="text/plain")
    return HTMLResponse(message, status_code=200, media_type="text/plain; charset=utf-8")


@app.post("/wecom/callback", response_class=HTMLResponse)
async def api_wecom_callback_receive(request: Request):
    signature = request.query_params.get("msg_signature", "")
    timestamp = request.query_params.get("timestamp", "")
    nonce = request.query_params.get("nonce", "")
    try:
        root = ET.fromstring(await request.body())
        encrypted = str(root.findtext("Encrypt") or "").strip()
    except Exception:
        return HTMLResponse("invalid xml", status_code=400, media_type="text/plain")
    if not encrypted or not verify_wecom_signature(signature, timestamp, nonce, encrypted):
        return HTMLResponse("invalid signature", status_code=403, media_type="text/plain")
    try:
        decrypt_wecom_message(encrypted)
    except (ValueError, RuntimeError):
        return HTMLResponse("invalid encrypted payload", status_code=400, media_type="text/plain")
    return HTMLResponse("", status_code=200, media_type="text/plain")


async def serverchan_proxy_response(request, proxy_key, api_path):
    if not secrets.compare_digest(str(proxy_key), SERVERCHAN_PROXY_KEY):
        return JSONResponse({"errcode": -1, "errmsg": "not found"}, status_code=404)
    body = await request.body()
    status_code, payload = await asyncio.to_thread(
        request_wecom_upstream,
        request.method,
        api_path,
        request.url.query,
        body,
        request.headers.get("content-type", ""),
    )
    return JSONResponse(payload, status_code=status_code)


@app.get("/serverchan/{proxy_key}/cgi-bin/{api_path:path}")
async def api_serverchan_proxy_get(request: Request, proxy_key: str, api_path: str):
    return await serverchan_proxy_response(request, proxy_key, api_path)


@app.post("/serverchan/{proxy_key}/cgi-bin/{api_path:path}")
async def api_serverchan_proxy_post(request: Request, proxy_key: str, api_path: str):
    return await serverchan_proxy_response(request, proxy_key, api_path)


@app.post("/api/worker/serverchan/setup")
async def api_worker_serverchan_setup(request: Request):
    if not worker_authorized(request):
        return unauthorized_response()
    return serverchan_setup_payload()


@app.get("/", response_class=HTMLResponse)
def home():
    try:
        guide_html = JSON_DATA_GUIDE_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        guide_html = ""
    return HTML.replace("__SUPER_BRAND_ICON__", BRAND_ICON_DATA_URI).replace(
        "<!-- JSON_DATA_GUIDE -->", guide_html or DEFAULT_JSON_DATA_GUIDE_HTML
    )


@app.get("/api/service-status")
async def api_service_status():
    status, document = await asyncio.to_thread(
        _control_internal_request, "status"
    )
    return _internal_json_response(status, document)


@app.post("/api/query")
async def api_query(request: Request):
    try:
        data = await request.json()
    except Exception:
        data = None
    if type(data) is not dict or set(data) != {"code"}:
        return JSONResponse(
            {"ok": False, "message": "查询参数无效"}, status_code=400
        )
    code = data.get("code")
    if type(code) is not str:
        return JSONResponse(
            {"ok": False, "message": "查询参数无效"}, status_code=400
        )
    status, document = await asyncio.to_thread(
        _control_internal_request, "precheck", {"code": code.strip()}
    )
    return _internal_json_response(status, document)


@app.post("/api/order-query")
async def api_order_query(request: Request):
    try:
        data = await request.json()
    except Exception:
        data = None
    if type(data) is not dict or set(data) != {"code"}:
        return JSONResponse(
            {"ok": False, "message": "查询参数无效"}, status_code=400
        )
    code = data.get("code")
    if type(code) is not str:
        return JSONResponse(
            {"ok": False, "message": "查询参数无效"}, status_code=400
        )
    status, document = await asyncio.to_thread(
        _control_internal_request,
        "query",
        {"code": code.strip()},
    )
    return _internal_json_response(status, document)


@app.post("/api/session-preview")
async def api_session_preview(request: Request):
    try:
        data = await request.json()
    except Exception:
        data = None
    if type(data) is not dict or set(data) != {"code", "account"}:
        return JSONResponse(
            {"ok": False, "message": "Session JSON 错误，请重新提交。"},
            status_code=400,
        )
    code = data.get("code")
    account = data.get("account")
    if type(code) is not str or type(account) is not str:
        return JSONResponse(
            {"ok": False, "message": "Session JSON 错误，请重新提交。"},
            status_code=400,
        )
    status, document = await asyncio.to_thread(
        _control_internal_request,
        "preview",
        {"code": code.strip(), "session_json": account},
    )
    return _internal_json_response(status, document)


@app.post("/api/submit")
async def api_submit(request: Request):
    try:
        data = await request.json()
    except Exception:
        data = None
    if type(data) is not dict or set(data) != {"session_validation_token"}:
        return JSONResponse(
            {"ok": False, "message": "提交凭证无效或已失效"}, status_code=400
        )
    validation_token = data.get("session_validation_token")
    if type(validation_token) is not str or not validation_token.strip():
        return JSONResponse(
            {"ok": False, "message": "提交凭证无效或已失效"}, status_code=400
        )
    status, document = await asyncio.to_thread(
        _control_internal_request,
        "submit",
        {"validation_token": validation_token.strip()},
    )
    return _internal_json_response(status, document)


@app.post("/api/worker/submission-status")
async def api_worker_submission_status(request: Request):
    if not worker_authorized(request):
        return unauthorized_response()
    try:
        data = await request.json()
    except Exception:
        data = {}

    c = conn()
    try:
        c.execute("begin immediate")
        if run_order_maintenance(c):
            c.commit()
            c.execute("begin immediate")
        timestamp = now()
        if "remote_dispatch_enabled" in data:
            dispatch_enabled = 1 if bool(data.get("remote_dispatch_enabled")) else 0
            dispatch_faulted = 1 if bool(data.get("remote_dispatch_faulted")) else 0
            dispatch_message = str(
                data.get("remote_dispatch_message")
                or ("美国 Chrome 派单已开启" if dispatch_enabled else "美国 Chrome 派单已关闭")
            ).strip()[:160]
            c.execute(
                "update service_settings set remote_dispatch_enabled=?,"
                "remote_dispatch_faulted=?,remote_dispatch_message=?,"
                "remote_dispatch_updated_at=?,submissions_enabled=case when ?=0 then 0 "
                "else submissions_enabled end,closed_message=case when ?=0 then ? "
                "else closed_message end,updated_at=? where id=1",
                (
                    dispatch_enabled,
                    dispatch_faulted,
                    dispatch_message,
                    timestamp,
                    dispatch_enabled,
                    dispatch_enabled,
                    dispatch_message,
                    timestamp,
                ),
            )
        if "enabled" in data:
            enabled = 1 if bool(data.get("enabled")) else 0
            message = str(data.get("message") or "当前暂停接单，请稍后再试").strip()
            if len(message) > 160:
                message = message[:160]
            if enabled:
                settings = c.execute("select * from service_settings where id=1").fetchone()
                worker = c.execute(
                    "select * from workers where worker_id=? and browser_type=? and display_id=?",
                    (PRODUCTION_WORKER_ID, PRODUCTION_BROWSER_TYPE, PRODUCTION_DISPLAY_ID),
                ).fetchone()
                if not settings or not bool(settings["remote_dispatch_enabled"]):
                    c.rollback()
                    return JSONResponse(
                        {"ok": False, "message": "请先由操作员开启美国 Chrome 派单"},
                        status_code=409,
                    )
                if not registered_worker_is_online(worker):
                    c.rollback()
                    return JSONResponse(
                        {"ok": False, "message": "美国 Chrome 工作机心跳未在 90 秒内更新"},
                        status_code=409,
                    )
                if active_order_row(c) is not None:
                    c.rollback()
                    return JSONResponse(
                        {"ok": False, "message": SINGLE_ACTIVE_ORDER_MESSAGE},
                        status_code=409,
                    )
            c.execute(
                "update service_settings set submissions_enabled=?,closed_message=?,updated_at=? where id=1",
                (enabled, message, timestamp),
            )
        if "require_worker_online" in data:
            c.execute(
                "update service_settings set require_worker_online=?,updated_at=? where id=1",
                (1, timestamp),
            )
        if "account_retention_days" in data:
            retention_days = max(1, min(int(data.get("account_retention_days") or 7), 365))
            c.execute(
                "update service_settings set account_retention_days=?,updated_at=? where id=1",
                (retention_days, timestamp),
            )
        c.commit()
        return submission_service_payload(c)
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


@app.post("/api/worker/heartbeat")
async def api_worker_heartbeat(request: Request):
    if not worker_authorized(request):
        return unauthorized_response()
    try:
        data = await request.json()
    except Exception:
        data = {}
    identity_error = remote_identity_error(data)
    if identity_error:
        return JSONResponse({"ok": False, "message": identity_error}, status_code=403)
    runtime_state = str(data.get("runtime_state") or "idle").strip().lower()
    if runtime_state not in {"idle", "busy"}:
        return JSONResponse(
            {"ok": False, "message": "runtime_state 只能是 idle 或 busy"},
            status_code=400,
        )
    current_order_id = None
    try:
        supplied_order_id = data.get("current_order_id", data.get("order_id"))
        if supplied_order_id not in (None, ""):
            current_order_id = int(supplied_order_id)
    except Exception:
        return JSONResponse({"ok": False, "message": "current_order_id 不正确"}, status_code=400)
    if runtime_state == "busy" and not current_order_id:
        return JSONResponse(
            {"ok": False, "message": "busy 心跳必须携带 current_order_id"},
            status_code=400,
        )
    c = conn()
    try:
        t = now()
        c.execute("begin immediate")
        timeout_count = run_order_maintenance(c)
        if timeout_count:
            c.commit()
            c.execute("begin immediate")
        order = None
        if runtime_state == "busy":
            order = c.execute(
                "select * from orders where id=? and worker_id=? and remote_claimed_at is not null",
                (current_order_id, PRODUCTION_WORKER_ID),
            ).fetchone()
            if not order or order["status"] not in {"processing", "manual_required"}:
                c.rollback()
                return JSONResponse(
                    {"ok": False, "message": "当前订单不属于固定 Chrome 工作机"},
                    status_code=409,
                )
        else:
            active = c.execute(
                "select id from orders where worker_id=? and remote_claimed_at is not null "
                "and status='processing' order by id limit 1",
                (PRODUCTION_WORKER_ID,),
            ).fetchone()
            if active:
                c.rollback()
                return JSONResponse(
                    {
                        "ok": False,
                        "message": "固定 Chrome 工作机仍有处理中订单",
                        "current_order_id": active["id"],
                    },
                    status_code=409,
                )
        c.execute(
            "insert into workers(worker_id,browser_type,display_id,status,runtime_state,"
            "current_order_id,current_stage,needs_manual,last_seen_at,heartbeat_timeout_seconds,"
            "created_at,updated_at) values(?,?,?,?,?,?,?,?,?,?,?,?) "
            "on conflict(worker_id) do update set browser_type=excluded.browser_type,"
            "display_id=excluded.display_id,status=excluded.status,"
            "runtime_state=excluded.runtime_state,current_order_id=excluded.current_order_id,"
            "current_stage=excluded.current_stage,needs_manual=excluded.needs_manual,"
            "last_seen_at=excluded.last_seen_at,"
            "heartbeat_timeout_seconds=excluded.heartbeat_timeout_seconds,"
            "updated_at=excluded.updated_at",
            (
                PRODUCTION_WORKER_ID,
                PRODUCTION_BROWSER_TYPE,
                PRODUCTION_DISPLAY_ID,
                "online",
                runtime_state,
                current_order_id,
                "",
                1 if order and order["status"] == "manual_required" else 0,
                t,
                WORKER_HEARTBEAT_TIMEOUT_SECONDS,
                t,
                t,
            ),
        )
        c.execute(
            "update service_settings set worker_id=?,worker_status=?,worker_last_seen_at=?,updated_at=? where id=1",
            (PRODUCTION_WORKER_ID, "online", t, t),
        )
        c.commit()
        payload = submission_service_payload(c)
        payload["heartbeat_timeout_detected"] = bool(timeout_count)
        registered = c.execute(
            "select * from workers where worker_id=?",
            (PRODUCTION_WORKER_ID,),
        ).fetchone()
        payload["worker"] = worker_payload(registered)
        return payload
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


@app.post("/api/worker/workers")
async def api_worker_workers(request: Request):
    if not worker_authorized(request):
        return unauthorized_response()
    c = conn()
    try:
        run_order_maintenance(c)
        c.commit()
        rows = c.execute(
            "select * from workers where worker_id=? and browser_type=? and display_id=?",
            (PRODUCTION_WORKER_ID, PRODUCTION_BROWSER_TYPE, PRODUCTION_DISPLAY_ID),
        ).fetchall()
        return {
            "ok": True,
            "count": len(rows),
            "online_count": sum(1 for row in rows if registered_worker_is_online(row)),
            "workers": [worker_payload(row) for row in rows],
        }
    finally:
        c.close()


@app.post("/api/worker/lease")
async def api_worker_lease(request: Request):
    if not worker_authorized(request):
        return unauthorized_response()
    data = await request.json()
    try:
        order_id = int(data.get("order_id"))
    except Exception:
        return JSONResponse({"ok": False, "message": "order_id 不正确"}, status_code=400)
    c = conn()
    try:
        c.execute("begin immediate")
        if run_order_maintenance(c):
            c.commit()
            c.execute("begin immediate")
        order = c.execute("select * from orders where id=?", (order_id,)).fetchone()
        if not order:
            c.rollback()
            return JSONResponse({"ok": False, "message": "订单不存在"}, status_code=404)
        conflict = legacy_remote_mutation_conflict(order)
        if conflict is not None:
            c.rollback()
            return conflict
        if order["status"] != "processing":
            c.rollback()
            return JSONResponse(
                {"ok": False, "message": f"订单已经不是自动处理状态：{order['status']}"},
                status_code=409,
            )
        error = lease_error(order, data)
        if error:
            c.rollback()
            return JSONResponse({"ok": False, "message": error}, status_code=409)
        stage = str(data.get("stage") or order["stage"] or "processing").strip()[:80]
        stage_message = str(data.get("message") or order["stage_message"] or "").strip()[:500]
        t = now()
        expires_at = future_time(WORKER_LEASE_SECONDS)
        c.execute(
            "update orders set lease_expires_at=?,stage=?,stage_message=?,stage_updated_at=?,updated_at=? where id=?",
            (expires_at, stage, stage_message, t, t, order_id),
        )
        sync_worker_for_order(c, order, "busy", stage)
        c.commit()
        updated = c.execute("select * from orders where id=?", (order_id,)).fetchone()
        return {"ok": True, "message": "订单租约已续期", "order": order_payload(updated)}
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


@app.post("/api/worker/stage")
async def api_worker_stage(request: Request):
    if not worker_authorized(request):
        return unauthorized_response()
    data = await request.json()
    try:
        order_id = int(data.get("order_id"))
    except Exception:
        return JSONResponse({"ok": False, "message": "order_id 不正确"}, status_code=400)
    stage = str(data.get("stage") or "").strip()[:80]
    if not stage:
        return JSONResponse({"ok": False, "message": "stage 不能为空"}, status_code=400)
    c = conn()
    try:
        c.execute("begin immediate")
        if run_order_maintenance(c):
            c.commit()
            c.execute("begin immediate")
        order = c.execute("select * from orders where id=?", (order_id,)).fetchone()
        if not order:
            c.rollback()
            return JSONResponse({"ok": False, "message": "订单不存在"}, status_code=404)
        conflict = legacy_remote_mutation_conflict(order)
        if conflict is not None:
            c.rollback()
            return conflict
        if order["status"] != "processing":
            c.rollback()
            return JSONResponse(
                {"ok": False, "message": f"订单已停止自动执行：{order['status']}"},
                status_code=409,
            )
        error = lease_error(order, data)
        if error:
            c.rollback()
            return JSONResponse({"ok": False, "message": error}, status_code=409)
        message = str(data.get("message") or "").strip()[:500]
        t = now()
        expires_at = future_time(WORKER_LEASE_SECONDS)
        subscription_status = order["subscription_status"] or "pending"
        subscription_succeeded_at = order["subscription_succeeded_at"]
        renewal_cancel_status = order["renewal_cancel_status"] or "not_started"
        renewal_cancelled_at = order["renewal_cancelled_at"]
        renewal_cancel_message = order["renewal_cancel_message"] or ""

        if stage in SUBSCRIPTION_SUCCESS_STAGES:
            subscription_status = "success"
            subscription_succeeded_at = subscription_succeeded_at or t
        elif stage == "payment_failed" and not subscription_succeeded_at:
            subscription_status = "failed"

        if stage == "subscription_cancelled":
            renewal_cancel_status = "success"
            renewal_cancelled_at = renewal_cancelled_at or t
            renewal_cancel_message = message
        elif stage in RENEWAL_CANCELLATION_RUNNING_STAGES or stage.startswith("cancel-"):
            renewal_cancel_status = "in_progress"
            renewal_cancel_message = message

        c.execute(
            "update orders set stage=?,stage_message=?,stage_updated_at=?,"
            "subscription_status=?,subscription_succeeded_at=?,renewal_cancel_status=?,"
            "renewal_cancelled_at=?,renewal_cancel_message=?,lease_expires_at=?,updated_at=? where id=?",
            (
                stage,
                message,
                t,
                subscription_status,
                subscription_succeeded_at,
                renewal_cancel_status,
                renewal_cancelled_at,
                renewal_cancel_message,
                expires_at,
                t,
                order_id,
            ),
        )
        sync_worker_for_order(c, order, "busy", stage)
        c.commit()
        updated = c.execute("select * from orders where id=?", (order_id,)).fetchone()
        return {"ok": True, "message": "执行阶段已更新", "order": order_payload(updated)}
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


@app.post("/api/worker/account-profile")
async def api_worker_account_profile(request: Request):
    """Store the account name/plan verified by the execution script."""
    if not worker_authorized(request):
        return unauthorized_response()
    data = await request.json()
    try:
        order_id = int(data.get("order_id"))
    except Exception:
        return JSONResponse({"ok": False, "message": "order_id 不正确"}, status_code=400)

    customer_name = str(data.get("customer_name") or "").strip()[:200]
    verified_email = str(data.get("account_email") or data.get("verified_email") or "").strip()[:200]
    account_plan = str(data.get("account_plan") or "").strip()[:200]
    profile_error = str(data.get("internal_reason") or "").strip()[:500]
    if not customer_name and not verified_email and not account_plan:
        return JSONResponse(
            {"ok": False, "message": "账户名称、邮箱和套餐至少填写一项"},
            status_code=400,
        )

    c = conn()
    try:
        c.execute("begin immediate")
        if run_order_maintenance(c):
            c.commit()
            c.execute("begin immediate")
        order = c.execute("select * from orders where id=?", (order_id,)).fetchone()
        if not order:
            c.rollback()
            return JSONResponse({"ok": False, "message": "订单不存在"}, status_code=404)
        conflict = legacy_remote_mutation_conflict(order)
        if conflict is not None:
            c.rollback()
            return conflict
        if order["status"] != "processing":
            c.rollback()
            return JSONResponse(
                {"ok": False, "message": f"订单已停止自动执行：{order['status']}"},
                status_code=409,
            )
        error = lease_error(order, data)
        if error:
            c.rollback()
            return JSONResponse({"ok": False, "message": error}, status_code=409)

        t = now()
        next_name = customer_name or order["customer_name"] or ""
        next_plan = account_plan or order["account_plan"] or ""
        next_email = verified_email or order["verified_email"] or ""
        c.execute(
            "update orders set customer_name=?,verified_email=?,account_plan=?,"
            "account_profile_error=?,stage_updated_at=?,updated_at=? where id=?",
            (next_name, next_email, next_plan, profile_error, t, t, order_id),
        )
        sync_worker_for_order(c, order, "busy", "account_profile")
        c.commit()
        updated = c.execute("select * from orders where id=?", (order_id,)).fetchone()
        return {
            "ok": True,
            "message": "脚本识别的账户信息已更新",
            "order": order_payload(updated),
        }
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


@app.post("/api/worker/peek")
async def api_worker_peek(request: Request):
    if not worker_authorized(request):
        return unauthorized_response()
    try:
        data = await request.json()
    except Exception:
        data = {}
    try:
        limit = int(data.get("limit", 1))
    except Exception:
        limit = 1
    remote_request = any(
        key in data for key in ("worker_id", "browser_type", "display_id")
    )
    if remote_request:
        identity_error = remote_identity_error(data)
        if identity_error:
            return JSONResponse({"ok": False, "message": identity_error}, status_code=403)
        limit = 1
    limit = max(1, min(limit, 10))

    c = conn()
    try:
        run_order_maintenance(c)
        c.commit()
        rows = c.execute(
            "select * from orders where status='submitted' and remote_claimed_at is null "
            "order by id asc limit ?",
            (limit,),
        ).fetchall()
        tasks = [
            remote_order_payload(row) if remote_request else order_payload(row)
            for row in rows
        ]
        return {"ok": True, "count": len(tasks), "tasks": tasks}
    finally:
        c.close()


@app.post("/api/worker/claim")
async def api_worker_claim(request: Request):
    if not worker_authorized(request):
        return unauthorized_response()
    try:
        data = await request.json()
    except Exception:
        data = {}
    identity_error = remote_identity_error(data)
    if identity_error:
        return JSONResponse({"ok": False, "message": identity_error}, status_code=403)
    expected_order_id = None
    try:
        if data.get("expected_order_id") not in (None, ""):
            expected_order_id = int(data.get("expected_order_id"))
    except Exception:
        return JSONResponse({"ok": False, "message": "expected_order_id 不正确"}, status_code=400)
    c = conn()
    try:
        c.execute("begin immediate")
        run_order_maintenance(c)
        t = now()
        settings = c.execute("select * from service_settings where id=1").fetchone()
        active_order = c.execute(
            "select id,status from orders where status in ('processing','manual_required') "
            "order by id limit 1"
        ).fetchone()
        if active_order:
            runtime_state = (
                "manual_required"
                if active_order["status"] == "manual_required"
                else "busy"
            )
            c.execute(
                "update workers set runtime_state=?,current_order_id=?,current_stage='',"
                "needs_manual=?,updated_at=? where worker_id=?",
                (
                    runtime_state,
                    active_order["id"],
                    1 if runtime_state == "manual_required" else 0,
                    t,
                    PRODUCTION_WORKER_ID,
                ),
            )
            c.commit()
            return {
                "ok": True,
                "claimed": False,
                "task": None,
                "message": (
                    "当前存在待人工确认订单，禁止派发新订单"
                    if runtime_state == "manual_required"
                    else "固定 Chrome 工作机已有处理中订单"
                ),
            }
        c.execute(
            "insert into workers(worker_id,browser_type,display_id,status,runtime_state,"
            "current_order_id,current_stage,needs_manual,last_seen_at,heartbeat_timeout_seconds,"
            "created_at,updated_at) values(?,?,?,?,?,?,?,?,?,?,?,?) "
            "on conflict(worker_id) do update set browser_type=excluded.browser_type,"
            "display_id=excluded.display_id,status='online',runtime_state='idle',"
            "current_order_id=null,current_stage='',needs_manual=0,"
            "last_seen_at=excluded.last_seen_at,heartbeat_timeout_seconds=excluded.heartbeat_timeout_seconds,"
            "updated_at=excluded.updated_at",
            (
                PRODUCTION_WORKER_ID,
                PRODUCTION_BROWSER_TYPE,
                PRODUCTION_DISPLAY_ID,
                "online",
                "idle",
                None,
                "",
                0,
                t,
                WORKER_HEARTBEAT_TIMEOUT_SECONDS,
                t,
                t,
            ),
        )
        c.execute(
            "update service_settings set worker_id=?,worker_status='online',"
            "worker_last_seen_at=?,updated_at=? where id=1",
            (PRODUCTION_WORKER_ID, t, t),
        )
        if not settings or not bool(settings["remote_dispatch_enabled"]):
            c.commit()
            return {
                "ok": True,
                "claimed": False,
                "task": None,
                "message": remote_dispatch_payload(settings)["message"],
            }
        if expected_order_id:
            row = c.execute(
                "select * from orders where id=? and status='submitted' "
                "and remote_claimed_at is null",
                (expected_order_id,),
            ).fetchone()
        else:
            row = c.execute(
                "select * from orders where status='submitted' and remote_claimed_at is null "
                "order by id asc limit 1"
            ).fetchone()
        if not row:
            c.commit()
            return {"ok": True, "claimed": False, "task": None}
        c.execute(
            "update orders set status='processing',result_message='',worker_id=?,"
            "remote_claimed_at=?,lease_token=null,lease_expires_at=null,"
            "stage='claimed',stage_message='美国 Chrome 已接单',stage_updated_at=?,updated_at=? "
            "where id=? and status='submitted' and remote_claimed_at is null",
            (PRODUCTION_WORKER_ID, t, t, t, row["id"]),
        )
        if c.execute("select changes()").fetchone()[0] != 1:
            c.rollback()
            return {"ok": True, "claimed": False, "task": None}
        c.execute(
            "update cdks set status='processing',updated_at=? where code=?",
            (t, row["code"]),
        )
        c.execute(
            "update workers set runtime_state='busy',current_order_id=?,current_stage='',"
            "needs_manual=0,updated_at=? where worker_id=?",
            (row["id"], t, PRODUCTION_WORKER_ID),
        )
        c.commit()
        claimed = c.execute("select * from orders where id=?", (row["id"],)).fetchone()
        return {
            "ok": True,
            "claimed": True,
            "task": remote_order_payload(claimed),
        }
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


@app.post("/api/worker/release")
async def api_worker_release(request: Request):
    if not worker_authorized(request):
        return unauthorized_response()
    data = await request.json()
    try:
        order_id = int(data.get("order_id"))
    except Exception:
        return JSONResponse({"ok": False, "message": "order_id 不正确"}, status_code=400)

    reason = (data.get("reason") or "测试任务已释放，等待重新处理").strip()
    c = conn()
    try:
        c.execute("begin immediate")
        if run_order_maintenance(c):
            c.commit()
            c.execute("begin immediate")
        order = c.execute("select * from orders where id=?", (order_id,)).fetchone()
        if not order:
            c.rollback()
            return JSONResponse({"ok": False, "message": "订单不存在"}, status_code=404)
        conflict = legacy_remote_mutation_conflict(order)
        if conflict is not None:
            c.rollback()
            return conflict
        if order["status"] == "submitted":
            c.rollback()
            return {"ok": True, "message": "订单已经是待处理状态", "order": order_payload(order)}
        if order["status"] != "processing":
            c.rollback()
            return JSONResponse(
                {"ok": False, "message": f"只有正在处理的订单可以释放，当前状态：{order['status']}"},
                status_code=409,
            )
        error = lease_error(order, data, allow_force=True)
        if error:
            c.rollback()
            return JSONResponse({"ok": False, "message": error}, status_code=409)

        t = now()
        c.execute(
            "update orders set status='submitted',result_message=?,lease_token=null,lease_expires_at=null,"
            "worker_id=null,stage='queued',stage_message=?,stage_updated_at=?,updated_at=? "
            "where id=? and status='processing'",
            (reason, reason, t, t, order_id),
        )
        c.execute("update cdks set status='submitted',updated_at=? where code=?", (t, order["code"]))
        sync_worker_for_order(c, order, "idle")
        c.commit()
        released = c.execute("select * from orders where id=?", (order_id,)).fetchone()
        return {"ok": True, "message": "订单已释放并恢复为待处理", "order": order_payload(released)}
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def process_remote_worker_result(order_id, status, message):
    c = conn()
    try:
        c.execute("begin immediate")
        run_order_maintenance(c)
        order = c.execute("select * from orders where id=?", (order_id,)).fetchone()
        if not order:
            record_remote_result_audit(
                c,
                order_id,
                status,
                "missing",
                "rejected_unclaimed",
                message,
            )
            c.commit()
            return JSONResponse(
                {
                    "ok": False,
                    "accepted": False,
                    "order_id": order_id,
                    "status": status,
                    "message": "订单不存在或从未派给固定 Chrome 工作机",
                },
                status_code=409,
            )
        if not order["remote_claimed_at"] or order["worker_id"] != PRODUCTION_WORKER_ID:
            record_remote_result_audit(
                c,
                order_id,
                status,
                order["status"],
                "rejected_unclaimed",
                message,
            )
            c.commit()
            return JSONResponse(
                {
                    "ok": False,
                    "accepted": False,
                    "order_id": order_id,
                    "status": status,
                    "message": "订单未由固定 Chrome 工作机接收",
                },
                status_code=409,
            )

        prior_status = str(order["status"] or "")
        prior_source = str(order["result_source"] or "")
        if status == "manual_review":
            fault_message = message or "美国 Chrome 请求人工复核，派单和客户提交已关闭"
            fault_timestamp = now()
            gate_update = c.execute(
                "update service_settings set submissions_enabled=0,closed_message=?,"
                "remote_dispatch_enabled=0,remote_dispatch_faulted=1,"
                "remote_dispatch_message=?,remote_dispatch_updated_at=?,updated_at=? where id=1",
                (
                    fault_message,
                    fault_message,
                    fault_timestamp,
                    fault_timestamp,
                ),
            )
            if gate_update.rowcount != 1:
                raise RuntimeError("人工复核结果未能持久关闭提交和远程派单")
        same_remote_result = (
            status == "success"
            and prior_status == "success"
            and prior_source == "remote_worker_success"
        ) or (
            status == "manual_review"
            and prior_status == "manual_required"
            and prior_source == "remote_worker_manual_review"
        )
        if same_remote_result:
            record_remote_result_audit(
                c,
                order_id,
                status,
                prior_status,
                "accepted_idempotent",
                message,
            )
            c.commit()
            return {
                "ok": True,
                "accepted": True,
                "idempotent": True,
                "order_id": order_id,
                "status": status,
                "code": order["code"],
                "email": order["email"] or "",
            }

        manually_closed = bool(order["manual_closed_at"]) or prior_source == "manual_console"
        if manually_closed:
            if status == "manual_review":
                record_remote_result_audit(
                    c,
                    order_id,
                    status,
                    prior_status,
                    "reconciled_manual_review_after_manual_close",
                    message,
                )
                c.commit()
                return {
                    "ok": True,
                    "accepted": True,
                    "idempotent": True,
                    "order_id": order_id,
                    "status": status,
                    "code": order["code"],
                    "email": order["email"] or "",
                }
            agrees = (
                status == "success" and prior_status == "success"
            )
            if agrees:
                record_remote_result_audit(
                    c,
                    order_id,
                    status,
                    prior_status,
                    "accepted_after_manual_close_idempotent",
                    message,
                )
                c.commit()
                return {
                    "ok": True,
                    "accepted": True,
                    "idempotent": True,
                    "order_id": order_id,
                    "status": status,
                    "code": order["code"],
                    "email": order["email"] or "",
                }
            conflict_message = (
                f"迟到结果 {status} 与人工结案状态 {prior_status} 冲突，未覆盖人工结案"
            )
            record_remote_result_audit(
                c,
                order_id,
                status,
                prior_status,
                "rejected_manual_conflict",
                message,
            )
            c.execute(
                "update orders set result_conflict=?,result_conflict_at=?,updated_at=updated_at "
                "where id=?",
                (conflict_message, now(), order_id),
            )
            c.commit()
            return JSONResponse(
                {
                    "ok": False,
                    "accepted": False,
                    "order_id": order_id,
                    "status": status,
                    "message": conflict_message,
                },
                status_code=409,
            )

        if prior_status not in {"processing", "manual_required"}:
            conflict_message = f"订单当前状态 {prior_status} 不允许采用迟到结果 {status}"
            record_remote_result_audit(
                c,
                order_id,
                status,
                prior_status,
                "rejected_terminal_conflict",
                message,
            )
            c.execute(
                "update orders set result_conflict=?,result_conflict_at=?,updated_at=updated_at "
                "where id=?",
                (conflict_message, now(), order_id),
            )
            c.commit()
            return JSONResponse(
                {
                    "ok": False,
                    "accepted": False,
                    "order_id": order_id,
                    "status": status,
                    "message": conflict_message,
                },
                status_code=409,
            )

        t = now()
        late = prior_status == "manual_required"
        if status == "success":
            visible_message = message or "处理成功"
            order_status = "success"
            result_source = "remote_worker_success"
            subscription_status = "success"
            subscription_succeeded_at = order["subscription_succeeded_at"] or t
            needs_manual = 0
        else:
            visible_message = message or "美国 Chrome 请求人工复核"
            order_status = "manual_required"
            result_source = "remote_worker_manual_review"
            subscription_status = (
                order["subscription_status"]
                if order["subscription_succeeded_at"]
                else "error"
            )
            subscription_succeeded_at = order["subscription_succeeded_at"]
            needs_manual = 1
        c.execute(
            "update orders set status=?,result_message=?,result_source=?,"
            "stage=?,stage_message=?,stage_updated_at=?,subscription_status=?,"
            "subscription_succeeded_at=?,lease_token=null,lease_expires_at=null,"
            "completed_at=case when ?='success' then ? else completed_at end,"
            "account='',account_purged_at=coalesce(account_purged_at,?),updated_at=? where id=?",
            (
                order_status,
                visible_message,
                result_source,
                order_status,
                visible_message,
                t,
                subscription_status,
                subscription_succeeded_at,
                order_status,
                t,
                t,
                t,
                order_id,
            ),
        )
        c.execute(
            "update cdks set status=?,updated_at=? where code=?",
            (order_status, t, order["code"]),
        )
        c.execute(
            "update workers set runtime_state='idle',current_order_id=null,current_stage='',"
            "needs_manual=?,updated_at=? where worker_id=?",
            (needs_manual, t, PRODUCTION_WORKER_ID),
        )
        record_remote_result_audit(
            c,
            order_id,
            status,
            prior_status,
            "accepted_late" if late else "accepted",
            message,
        )
        c.commit()
        return {
            "ok": True,
            "accepted": True,
            "idempotent": False,
            "order_id": order_id,
            "status": status,
            "code": order["code"],
            "email": order["email"] or "",
        }
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


@app.post("/api/worker/result")
async def api_worker_result(request: Request):
    if not worker_authorized(request):
        return unauthorized_response()
    data = await request.json()
    try:
        order_id = int(data.get("order_id"))
    except Exception:
        return JSONResponse({"ok": False, "message": "order_id 不正确"}, status_code=400)

    status = str(data.get("status") or "").strip().lower()
    message = (data.get("message") or "").strip()
    manual_result = bool(data.get("manual_result"))
    if not manual_result:
        identity_error = remote_identity_error(data)
        if identity_error:
            return JSONResponse({"ok": False, "message": identity_error}, status_code=403)
        if status not in WORKER_RESULT_STATUSES:
            return JSONResponse(
                {"ok": False, "message": "status 只能是 success 或 manual_review"},
                status_code=400,
            )
        return process_remote_worker_result(order_id, status, message[:500])
    if status not in {"success", "failed"}:
        return JSONResponse(
            {"ok": False, "message": "人工结案状态只能是 success 或 failed"},
            status_code=400,
        )

    manual_success = status == "success"
    if manual_success:
        message = MANUAL_SUCCESS_MESSAGE
    if not message:
        message = "处理成功" if status == "success" else "处理失败"

    c = conn()
    try:
        c.execute("begin immediate")
        run_order_maintenance(c)
        order = c.execute("select * from orders where id=?", (order_id,)).fetchone()
        if not order:
            c.rollback()
            return JSONResponse({"ok": False, "message": "订单不存在"}, status_code=404)
        if order["remote_claimed_at"] and not (
            order["status"] == "manual_required"
            and order["result_source"]
            in {"heartbeat_timeout", "remote_worker_manual_review"}
        ):
            c.rollback()
            return JSONResponse(
                {
                    "ok": False,
                    "message": "远端订单仍在处理中或结果存在歧义；仅心跳超时转人工后允许人工结案",
                },
                status_code=409,
            )
        if order["status"] in ("success", "failed"):
            if order["status"] == status:
                replace_message = (
                    manual_success
                    and bool(data.get("force"))
                    and bool(data.get("replace_message"))
                    and order["result_message"] != message
                )
                if replace_message:
                    # Repair an already-completed order whose success text was
                    # polluted by an old failure reason. Keep completed_at and
                    # CDK accounting untouched; only refresh the visible result.
                    t = now()
                    c.execute(
                        "update orders set result_message=?,stage='success',stage_message=?,"
                        "stage_updated_at=?,result_source='manual_console',"
                        "manual_closed_at=coalesce(manual_closed_at,?),updated_at=? where id=?",
                        (message, message, t, t, t, order_id),
                    )
                    c.commit()
                    return {
                        "ok": True,
                        "message_replaced": True,
                        "message": "订单成功提示已更新",
                        "order_id": order_id,
                        "code": order["code"],
                        "email": order["email"] or "",
                        "status": status,
                        "status_label": STATUS_LABELS.get(status, status),
                        "result_message": message,
                    }
                t = now()
                c.execute(
                    "update orders set result_source='manual_console',"
                    "manual_closed_at=coalesce(manual_closed_at,?),updated_at=? where id=?",
                    (t, t, order_id),
                )
                c.commit()
                return {
                    "ok": True,
                    "idempotent": True,
                    "message": "该处理结果此前已经回传",
                    "order_id": order_id,
                    "code": order["code"],
                    "status": status,
                    "status_label": STATUS_LABELS.get(status, status),
                    "result_message": order["result_message"] or message,
                }
            if not bool(data.get("force")):
                c.rollback()
                return JSONResponse(
                    {"ok": False, "message": f"订单已经是终态 {order['status']}，不能被相反结果覆盖"},
                    status_code=409,
                )
        elif order["status"] == "processing":
            error = lease_error(order, data, allow_force=True)
            if error:
                c.rollback()
                return JSONResponse({"ok": False, "message": error}, status_code=409)
        elif order["status"] == "manual_required":
            if not bool(data.get("force")):
                c.rollback()
                return JSONResponse(
                    {"ok": False, "message": "转人工订单只能由中控台人工确认结果"},
                    status_code=409,
                )
        elif not bool(data.get("force")):
            c.rollback()
            return JSONResponse(
                {"ok": False, "message": f"当前订单状态不允许回传结果：{order['status']}"},
                status_code=409,
            )
        t = now()
        subscription_status = order["subscription_status"] or "pending"
        subscription_succeeded_at = order["subscription_succeeded_at"]
        renewal_cancel_status = order["renewal_cancel_status"] or "not_started"
        renewal_cancelled_at = order["renewal_cancelled_at"]
        renewal_cancel_message = order["renewal_cancel_message"] or ""
        if status == "success":
            subscription_status = "success"
            subscription_succeeded_at = subscription_succeeded_at or t
            if order["stage"] == "subscription_cancelled" or renewal_cancel_status == "success":
                renewal_cancel_status = "success"
                renewal_cancelled_at = renewal_cancelled_at or t
                renewal_cancel_message = renewal_cancel_message or message
            elif manual_success:
                renewal_cancel_status = "not_reported"
                renewal_cancel_message = "人工标记订阅成功，取消自动续费状态尚未由脚本确认"
        elif subscription_succeeded_at:
            renewal_cancel_status = "manual_required"
            renewal_cancel_message = message
        else:
            subscription_status = "failed"

        c.execute(
            "update orders set status=?,result_message=?,stage=?,stage_message=?,stage_updated_at=?,"
            "subscription_status=?,subscription_succeeded_at=?,renewal_cancel_status=?,"
            "renewal_cancelled_at=?,renewal_cancel_message=?,"
            "lease_token=null,lease_expires_at=null,completed_at=?,"
            "result_source='manual_console',manual_closed_at=?,"
            "result_conflict='',result_conflict_at=null,"
            "account='',account_purged_at=?,updated_at=? where id=?",
            (
                status,
                message,
                status,
                message,
                t,
                subscription_status,
                subscription_succeeded_at,
                renewal_cancel_status,
                renewal_cancelled_at,
                renewal_cancel_message,
                t,
                t,
                t,
                t,
                order_id,
            ),
        )
        c.execute("update cdks set status=?, updated_at=? where code=?", (status, t, order["code"]))
        sync_worker_for_order(c, order, "idle")
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()

    return {
        "ok": True,
        "message": "处理结果已回传",
        "order_id": order_id,
        "code": order["code"],
        "email": order["email"] or "",
        "status": status,
        "status_label": STATUS_LABELS.get(status, status),
        "result_message": message,
    }


@app.post("/api/worker/manual-required")
async def api_worker_manual_required(request: Request):
    if not worker_authorized(request):
        return unauthorized_response()
    data = await request.json()
    try:
        order_id = int(data.get("order_id"))
    except Exception:
        return JSONResponse({"ok": False, "message": "order_id 不正确"}, status_code=400)

    reason = (data.get("message") or "自动流程已停止，需要人工检查").strip()
    c = conn()
    try:
        c.execute("begin immediate")
        if run_order_maintenance(c):
            c.commit()
            c.execute("begin immediate")
        order = c.execute("select * from orders where id=?", (order_id,)).fetchone()
        if not order:
            c.rollback()
            return JSONResponse({"ok": False, "message": "订单不存在"}, status_code=404)
        conflict = legacy_remote_mutation_conflict(order)
        if conflict is not None:
            c.rollback()
            return conflict
        if order["status"] not in ("processing", "manual_required"):
            current_status = order["status"]
            c.rollback()
            return JSONResponse(
                {"ok": False, "message": f"只有正在处理的订单可以转人工，当前状态：{current_status}"},
                status_code=409,
            )
        if order["status"] == "processing":
            error = lease_error(order, data, allow_force=True)
            if error:
                c.rollback()
                return JSONResponse({"ok": False, "message": error}, status_code=409)

        t = now()
        subscription_succeeded_at = order["subscription_succeeded_at"]
        subscription_status = order["subscription_status"] or "pending"
        renewal_cancel_status = order["renewal_cancel_status"] or "not_started"
        renewal_cancel_message = order["renewal_cancel_message"] or ""
        if subscription_succeeded_at:
            renewal_cancel_status = "manual_required"
            renewal_cancel_message = reason
        else:
            subscription_status = "error"
        c.execute(
            "update orders set status='manual_required',result_message=?,stage='manual_required',"
            "stage_message=?,stage_updated_at=?,subscription_status=?,renewal_cancel_status=?,"
            "renewal_cancel_message=?,lease_token=null,lease_expires_at=null,"
            "completed_at=coalesce(completed_at,?),account='',"
            "account_purged_at=coalesce(account_purged_at,?),updated_at=? where id=?",
            (
                reason,
                reason,
                t,
                subscription_status,
                renewal_cancel_status,
                renewal_cancel_message,
                t,
                t,
                t,
                order_id,
            ),
        )
        c.execute(
            "update cdks set status='manual_required',updated_at=? where code=?",
            (t, order["code"]),
        )
        sync_worker_for_order(c, order, "manual_required", "manual_required", needs_manual=True)
        c.commit()
        updated = c.execute("select * from orders where id=?", (order_id,)).fetchone()
        payload = order_payload(updated)
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()

    return {
        "ok": True,
        "message": "订单已标记为需要手动处理",
        "order": payload,
    }


@app.post("/api/worker/orders")
async def api_worker_orders(request: Request):
    if not worker_authorized(request):
        return unauthorized_response()
    try:
        data = await request.json()
    except Exception:
        data = {}

    status = (data.get("status") or "").strip()
    keyword = (data.get("keyword") or "").strip()
    include_account = bool(data.get("include_account", False))
    limit = clamp_int(data.get("limit"), 50, 1, 200)
    offset = clamp_int(data.get("offset"), 0, 0, 1000000)

    where = []
    params = []
    if status and status != "all":
        where.append("status=?")
        params.append(status)
    if keyword:
        where.append("(code like ? or email like ? or account like ?)")
        like = f"%{keyword}%"
        params.extend([like, like, like])
    where_sql = " where " + " and ".join(where) if where else ""

    c = conn()
    try:
        run_order_maintenance(c)
        c.commit()
        total = c.execute(f"select count(*) from orders{where_sql}", params).fetchone()[0]
        rows = c.execute(
            f"select * from orders{where_sql} order by id desc limit ? offset ?",
            params + [limit, offset],
        ).fetchall()
        return {
            "ok": True,
            "total": total,
            "limit": limit,
            "offset": offset,
            "orders": [order_summary_payload(row, include_account=include_account) for row in rows],
        }
    finally:
        c.close()


@app.post("/api/worker/orders/export")
async def api_worker_orders_export(request: Request):
    if not worker_authorized(request):
        return unauthorized_response()
    try:
        data = await request.json()
    except Exception:
        data = {}

    raw_ids = data.get("order_ids") or []
    order_ids = []
    seen = set()
    if isinstance(raw_ids, list):
        for item in raw_ids:
            try:
                order_id = int(item)
            except Exception:
                continue
            if order_id > 0 and order_id not in seen:
                order_ids.append(order_id)
                seen.add(order_id)

    c = conn()
    filters = {}
    if order_ids:
        placeholders = ",".join("?" for _ in order_ids)
        rows = c.execute(
            f"select * from orders where id in ({placeholders}) order by id desc",
            order_ids,
        ).fetchall()
        total = len(rows)
        filters = {"order_ids": order_ids}
    else:
        status = (data.get("status") or "").strip()
        raw_statuses = data.get("statuses") or []
        keyword = (data.get("keyword") or "").strip()
        start_at = (data.get("start_at") or "").strip()
        end_at = (data.get("end_at") or "").strip()
        limit = clamp_int(data.get("limit"), 10000, 1, 10000)
        where = []
        params = []
        statuses = []
        if isinstance(raw_statuses, list):
            for item in raw_statuses:
                item = str(item or "").strip()
                if item and item not in statuses:
                    statuses.append(item)
        if statuses:
            where.append("status in (" + ",".join("?" for _ in statuses) + ")")
            params.extend(statuses)
        elif status and status != "all":
            where.append("status=?")
            params.append(status)
        if keyword:
            where.append("(code like ? or email like ? or account like ?)")
            like = f"%{keyword}%"
            params.extend([like, like, like])
        if start_at:
            where.append("created_at>=?")
            params.append(start_at)
        if end_at:
            where.append("created_at<=?")
            params.append(end_at)
        where_sql = " where " + " and ".join(where) if where else ""
        total = c.execute(f"select count(*) from orders{where_sql}", params).fetchone()[0]
        rows = c.execute(
            f"select * from orders{where_sql} order by id desc limit ?",
            params + [limit],
        ).fetchall()
        filters = {
            "status": status,
            "statuses": statuses,
            "keyword": keyword,
            "start_at": start_at,
            "end_at": end_at,
            "limit": limit,
        }

    return {
        "ok": True,
        "total": total,
        "exported": len(rows),
        "exported_at": now(),
        "filters": filters,
        "orders": [order_summary_payload(row, include_account=True) for row in rows],
    }


@app.post("/api/worker/orders/delete")
async def api_worker_orders_delete(request: Request):
    if not worker_authorized(request):
        return unauthorized_response()
    try:
        data = await request.json()
    except Exception:
        data = {}

    raw_ids = data.get("order_ids") or []
    if not isinstance(raw_ids, list):
        return JSONResponse({"ok": False, "message": "order_ids 必须是数组"}, status_code=400)

    order_ids = []
    seen = set()
    for item in raw_ids:
        try:
            order_id = int(item)
        except Exception:
            continue
        if order_id > 0 and order_id not in seen:
            order_ids.append(order_id)
            seen.add(order_id)

    if not order_ids:
        return JSONResponse({"ok": False, "message": "请选择要删除的订单"}, status_code=400)
    if len(order_ids) > 200:
        return JSONResponse({"ok": False, "message": "单次最多删除 200 个订单"}, status_code=400)

    placeholders = ",".join("?" for _ in order_ids)
    c = conn()
    try:
        c.execute("begin immediate")
        rows = c.execute(
            f"select id,status from orders where id in ({placeholders})",
            order_ids,
        ).fetchall()
        found = {row["id"]: row["status"] for row in rows}
        missing = [order_id for order_id in order_ids if order_id not in found]
        blocked = [
            {
                "order_id": order_id,
                "status": status,
                "status_label": STATUS_LABELS.get(status, status),
            }
            for order_id, status in found.items()
            if status not in ORDER_DELETE_ALLOWED_STATUSES
        ]
        deletable = [
            order_id for order_id, status in found.items()
            if status in ORDER_DELETE_ALLOWED_STATUSES
        ]

        if not deletable:
            c.rollback()
            return JSONResponse(
                {
                    "ok": False,
                    "message": "没有可删除的订单。只能删除成功和失败状态。",
                    "deleted": 0,
                    "blocked": blocked,
                    "missing": missing,
                },
                status_code=400,
            )

        delete_placeholders = ",".join("?" for _ in deletable)
        delete_cursor = c.execute(f"delete from orders where id in ({delete_placeholders})", deletable)
        deleted = delete_cursor.rowcount
        c.commit()
    except Exception as exc:
        c.rollback()
        return JSONResponse({"ok": False, "message": str(exc)}, status_code=500)
    finally:
        c.close()

    parts = [f"已删除 {deleted} 个订单"]
    if blocked:
        parts.append(f"{len(blocked)} 个状态不允许删除")
    if missing:
        parts.append(f"{len(missing)} 个不存在")
    return {
        "ok": True,
        "message": "，".join(parts),
        "deleted": deleted,
        "blocked": blocked,
        "missing": missing,
    }


@app.post("/api/worker/order")
async def api_worker_order(request: Request):
    if not worker_authorized(request):
        return unauthorized_response()
    data = await request.json()
    order_id = data.get("order_id")
    code = (data.get("code") or "").strip()

    c = conn()
    try:
        run_order_maintenance(c)
        c.commit()
        order = None
        if order_id is not None:
            try:
                order_id = int(order_id)
            except Exception:
                return JSONResponse({"ok": False, "message": "order_id 不正确"}, status_code=400)
            order = c.execute("select * from orders where id=?", (order_id,)).fetchone()
        elif code:
            order = c.execute("select * from orders where code=? order by id desc limit 1", (code,)).fetchone()
        else:
            return JSONResponse({"ok": False, "message": "请提供 order_id 或 code"}, status_code=400)

        if not order:
            return JSONResponse({"ok": False, "message": "订单不存在"}, status_code=404)

        cdk = c.execute("select * from cdks where code=?", (order["code"],)).fetchone()
        payload = order_summary_payload(order, include_account=True)
        payload["cdk"] = cdk_summary_payload(cdk, order) if cdk else None
        return {"ok": True, "order": payload}
    finally:
        c.close()


@app.post("/api/worker/cdks")
async def api_worker_cdks(request: Request):
    if not worker_authorized(request):
        return unauthorized_response()
    try:
        data = await request.json()
    except Exception:
        data = {}

    status = (data.get("status") or "").strip()
    issue_status = (data.get("issue_status") or "all").strip().lower()
    keyword = (data.get("keyword") or "").strip()
    limit = clamp_int(data.get("limit"), 50, 1, 200)
    offset = clamp_int(data.get("offset"), 0, 0, 1000000)

    where = []
    params = []
    if status and status != "all":
        where.append("status=?")
        params.append(status)
    if issue_status == "issued":
        where.append("coalesce(issued_at,'')<>''")
    elif issue_status == "unissued":
        where.append("coalesce(issued_at,'')='' ")
    elif issue_status != "all":
        return JSONResponse({"ok": False, "message": "发放状态筛选值不正确"}, status_code=400)
    if keyword:
        where.append("(code like ? or coalesce(issued_to,'') like ? or coalesce(issue_note,'') like ?)")
        params.extend([f"%{keyword}%", f"%{keyword}%", f"%{keyword}%"])
    where_sql = " where " + " and ".join(where) if where else ""

    c = conn()
    try:
        total = c.execute(f"select count(*) from cdks{where_sql}", params).fetchone()[0]
        rows = c.execute(
            f"select * from cdks{where_sql} order by created_at desc, code desc limit ? offset ?",
            params + [limit, offset],
        ).fetchall()

        cdks = []
        for row in rows:
            latest_order = c.execute(
                "select * from orders where code=? order by id desc limit 1",
                (row["code"],),
            ).fetchone()
            cdks.append(cdk_summary_payload(row, latest_order))
    finally:
        c.close()

    return {
        "ok": True,
        "total": total,
        "limit": limit,
        "offset": offset,
        "issue_status": issue_status,
        "cdks": cdks,
    }


@app.post("/api/worker/cdks/generate")
async def api_worker_cdks_generate(request: Request):
    if not worker_authorized(request):
        return unauthorized_response()
    try:
        data = await request.json()
    except Exception:
        data = {}

    count, error = parse_cdk_generate_count(data.get("count"))
    if error:
        return JSONResponse({"ok": False, "message": error}, status_code=400)

    c = conn()
    generated = []
    try:
        c.execute("begin immediate")
        existing = {row["code"] for row in c.execute("select code from cdks")}
        batch_seen = set()
        attempts = 0
        max_attempts = count * 20 + 1000

        while len(generated) < count:
            attempts += 1
            if attempts > max_attempts:
                raise RuntimeError("生成次数过多仍未达到目标数量，请重新生成一次")
            code = make_cdk_code()
            if code in existing or code in batch_seen:
                continue
            generated.append(code)
            batch_seen.add(code)

        t = now()
        c.executemany(
            "insert into cdks(code,status,created_at,updated_at) values(?,?,?,?)",
            [(code, "unused", t, t) for code in generated],
        )
        c.commit()
    except Exception as exc:
        c.rollback()
        return JSONResponse({"ok": False, "message": str(exc)}, status_code=500)
    finally:
        c.close()

    return {
        "ok": True,
        "message": f"已生成 {len(generated)} 个 CDK，并写入云端数据库",
        "count": len(generated),
        "cdks": generated,
    }


@app.post("/api/worker/cdks/issue")
async def api_worker_cdks_issue(request: Request):
    if not worker_authorized(request):
        return unauthorized_response()
    try:
        data = await request.json()
    except Exception:
        data = {}

    code = str(data.get("code") or "").strip()
    issued_to = str(data.get("issued_to") or "").strip()
    issue_note = str(data.get("issue_note") or "").strip()
    ok, message = validate_cdk(code)
    if not ok:
        return JSONResponse({"ok": False, "message": message}, status_code=400)
    if len(issued_to) > CDK_ISSUED_TO_MAX_LENGTH:
        return JSONResponse(
            {"ok": False, "message": f"发放对象最多 {CDK_ISSUED_TO_MAX_LENGTH} 个字符"},
            status_code=400,
        )
    if len(issue_note) > CDK_ISSUE_NOTE_MAX_LENGTH:
        return JSONResponse(
            {"ok": False, "message": f"发放备注最多 {CDK_ISSUE_NOTE_MAX_LENGTH} 个字符"},
            status_code=400,
        )

    c = conn()
    try:
        c.execute("begin immediate")
        row = c.execute("select * from cdks where code=?", (code,)).fetchone()
        if not row:
            c.rollback()
            return JSONResponse({"ok": False, "message": "CDK 不存在"}, status_code=404)
        if row["status"] != "unused":
            c.rollback()
            return JSONResponse(
                {
                    "ok": False,
                    "conflict": True,
                    "message": f"该 CDK 已进入业务流程，当前状态为：{STATUS_LABELS.get(row['status'], row['status'])}",
                },
                status_code=409,
            )
        if row["issued_at"]:
            current_to = row["issued_to"] or "未填写领取人"
            c.rollback()
            return JSONResponse(
                {
                    "ok": False,
                    "conflict": True,
                    "message": f"该 CDK 已于 {row['issued_at']} 登记发放给：{current_to}，不能重复发放",
                    "cdk": cdk_summary_payload(row),
                },
                status_code=409,
            )

        t = now()
        update_cursor = c.execute(
            "update cdks set issued_to=?,issue_note=?,issued_at=?,issue_updated_at=?,updated_at=? "
            "where code=? and status='unused' and coalesce(issued_at,'')=''",
            (issued_to, issue_note, t, t, t, code),
        )
        if update_cursor.rowcount != 1:
            current = c.execute("select * from cdks where code=?", (code,)).fetchone()
            c.rollback()
            current_to = current["issued_to"] if current else "其他领取人"
            return JSONResponse(
                {
                    "ok": False,
                    "conflict": True,
                    "message": f"该 CDK 已被其他操作登记发放给：{current_to or '未填写领取人'}，本次没有覆盖原记录",
                },
                status_code=409,
            )
        saved = c.execute("select * from cdks where code=?", (code,)).fetchone()
        c.commit()
        return {
            "ok": True,
            "message": f"已登记发放给：{issued_to}" if issued_to else "已登记发放（未填写发放对象）",
            "cdk": cdk_summary_payload(saved),
        }
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


@app.post("/api/worker/cdks/issue-batch")
async def api_worker_cdks_issue_batch(request: Request):
    if not worker_authorized(request):
        return unauthorized_response()
    try:
        data = await request.json()
    except Exception:
        data = {}

    raw_codes = data.get("codes")
    if not isinstance(raw_codes, list):
        return JSONResponse({"ok": False, "message": "codes 必须是数组"}, status_code=400)
    if not raw_codes:
        return JSONResponse({"ok": False, "message": "请选择要登记发放的 CDK"}, status_code=400)
    if len(raw_codes) > CDK_ISSUE_BATCH_MAX_COUNT:
        return JSONResponse(
            {"ok": False, "message": f"单次最多批量登记 {CDK_ISSUE_BATCH_MAX_COUNT} 个 CDK"},
            status_code=400,
        )

    codes = []
    seen = set()
    for index, item in enumerate(raw_codes, start=1):
        if not isinstance(item, str):
            return JSONResponse(
                {"ok": False, "message": f"第 {index} 个 CDK 必须是字符串"},
                status_code=400,
            )
        code = item.strip()
        ok, message = validate_cdk(code)
        if not ok:
            return JSONResponse(
                {"ok": False, "message": f"第 {index} 个 CDK 无效：{message}"},
                status_code=400,
            )
        if code in seen:
            return JSONResponse(
                {"ok": False, "message": f"选择中包含重复 CDK：{code}"},
                status_code=400,
            )
        codes.append(code)
        seen.add(code)

    raw_issued_to = data.get("issued_to", "")
    raw_issue_note = data.get("issue_note", "")
    if not isinstance(raw_issued_to, str):
        return JSONResponse({"ok": False, "message": "发放对象必须是文本"}, status_code=400)
    if not isinstance(raw_issue_note, str):
        return JSONResponse({"ok": False, "message": "发放备注必须是文本"}, status_code=400)
    issued_to = raw_issued_to.strip()
    issue_note = raw_issue_note.strip()
    if len(issued_to) > CDK_ISSUED_TO_MAX_LENGTH:
        return JSONResponse(
            {"ok": False, "message": f"发放对象最多 {CDK_ISSUED_TO_MAX_LENGTH} 个字符"},
            status_code=400,
        )
    if len(issue_note) > CDK_ISSUE_NOTE_MAX_LENGTH:
        return JSONResponse(
            {"ok": False, "message": f"发放备注最多 {CDK_ISSUE_NOTE_MAX_LENGTH} 个字符"},
            status_code=400,
        )

    placeholders = ",".join("?" for _ in codes)
    c = conn()
    try:
        c.execute("begin immediate")
        rows = c.execute(
            f"select * from cdks where code in ({placeholders})",
            codes,
        ).fetchall()
        found = {row["code"]: row for row in rows}
        conflicts = []
        for code in codes:
            row = found.get(code)
            if row is None:
                conflicts.append(
                    {
                        "code": code,
                        "status": "missing",
                        "status_label": "不存在",
                        "reason": "CDK 不存在",
                    }
                )
            elif row["status"] != "unused":
                conflicts.append(
                    {
                        "code": code,
                        "status": row["status"],
                        "status_label": STATUS_LABELS.get(row["status"], row["status"]),
                        "reason": "已进入业务流程，不能登记发放",
                        "issued_to": row["issued_to"] or "",
                        "issued_at": row["issued_at"] or "",
                    }
                )
            elif row["issued_at"]:
                conflicts.append(
                    {
                        "code": code,
                        "status": row["status"],
                        "status_label": STATUS_LABELS.get(row["status"], row["status"]),
                        "reason": f"已登记发放给：{row['issued_to'] or '未填写领取人'}",
                        "issued_to": row["issued_to"] or "",
                        "issued_at": row["issued_at"] or "",
                    }
                )

        if conflicts:
            c.rollback()
            return JSONResponse(
                {
                    "ok": False,
                    "conflict": True,
                    "atomic": True,
                    "rolled_back": True,
                    "requested_count": len(codes),
                    "issued_count": 0,
                    "message": f"批量登记未执行：{len(conflicts)} 个 CDK 不可发放，整批没有写入",
                    "conflicts": conflicts,
                },
                status_code=409,
            )

        t = now()
        update_cursor = c.execute(
            "update cdks set issued_to=?,issue_note=?,issued_at=?,issue_updated_at=?,updated_at=? "
            f"where code in ({placeholders}) and status='unused' and coalesce(issued_at,'')=''",
            (issued_to, issue_note, t, t, t, *codes),
        )
        if update_cursor.rowcount != len(codes):
            c.rollback()
            return JSONResponse(
                {
                    "ok": False,
                    "conflict": True,
                    "atomic": True,
                    "rolled_back": True,
                    "requested_count": len(codes),
                    "issued_count": 0,
                    "message": "批量登记期间 CDK 状态发生变化，整批没有写入，请刷新后重试",
                },
                status_code=409,
            )

        saved_rows = c.execute(
            f"select * from cdks where code in ({placeholders})",
            codes,
        ).fetchall()
        saved_by_code = {row["code"]: row for row in saved_rows}
        c.commit()
        return {
            "ok": True,
            "atomic": True,
            "count": len(codes),
            "message": (
                f"已批量登记 {len(codes)} 个 CDK 发放给：{issued_to}"
                if issued_to
                else f"已批量登记 {len(codes)} 个 CDK（未填写发放对象）"
            ),
            "cdks": [cdk_summary_payload(saved_by_code[code]) for code in codes],
        }
    except Exception as exc:
        c.rollback()
        return JSONResponse(
            {
                "ok": False,
                "atomic": True,
                "rolled_back": True,
                "requested_count": len(codes),
                "issued_count": 0,
                "message": f"批量登记失败，整批没有写入：{exc}",
            },
            status_code=500,
        )
    finally:
        c.close()


@app.post("/api/worker/cdks/delete")
async def api_worker_cdks_delete(request: Request):
    if not worker_authorized(request):
        return unauthorized_response()
    try:
        data = await request.json()
    except Exception:
        data = {}

    raw_codes = data.get("codes") or []
    if not isinstance(raw_codes, list):
        return JSONResponse({"ok": False, "message": "codes 必须是数组"}, status_code=400)

    codes = []
    seen = set()
    for item in raw_codes:
        code = str(item or "").strip()
        if code and code not in seen:
            codes.append(code)
            seen.add(code)

    if not codes:
        return JSONResponse({"ok": False, "message": "请选择要删除的 CDK"}, status_code=400)
    if len(codes) > 200:
        return JSONResponse({"ok": False, "message": "单次最多删除 200 个 CDK"}, status_code=400)
    confirm_issued = bool(data.get("confirm_issued"))

    placeholders = ",".join("?" for _ in codes)
    c = conn()
    try:
        c.execute("begin immediate")
        rows = c.execute(
            f"select code,status,issued_at,issued_to from cdks where code in ({placeholders})",
            codes,
        ).fetchall()
        found = {row["code"]: row for row in rows}
        missing = [code for code in codes if code not in found]
        blocked = [
            {
                "code": code,
                "status": row["status"],
                "status_label": STATUS_LABELS.get(row["status"], row["status"]),
                "reason": (
                    "当前业务状态不允许删除"
                ),
            }
            for code, row in found.items()
            if row["status"] not in CDK_DELETE_ALLOWED_STATUSES
        ]
        deletable = [
            code for code, row in found.items()
            if row["status"] in CDK_DELETE_ALLOWED_STATUSES
        ]
        issued_deletable = [
            {
                "code": code,
                "issued_to": row["issued_to"] or "",
                "issued_at": row["issued_at"] or "",
            }
            for code, row in found.items()
            if row["status"] in CDK_DELETE_ALLOWED_STATUSES and bool(row["issued_at"])
        ]

        if issued_deletable and not confirm_issued:
            c.rollback()
            return JSONResponse(
                {
                    "ok": False,
                    "requires_confirmation": True,
                    "message": "所选 CDK 中包含已经登记发放的记录，请确认后再删除。",
                    "issued_cdks": issued_deletable,
                    "deleted": 0,
                    "blocked": blocked,
                    "missing": missing,
                },
                status_code=409,
            )

        if not deletable:
            c.rollback()
            return JSONResponse(
                {
                    "ok": False,
                    "message": "没有可删除的 CDK。",
                    "deleted": 0,
                    "blocked": blocked,
                    "missing": missing,
                },
                status_code=400,
            )

        delete_placeholders = ",".join("?" for _ in deletable)
        delete_cursor = c.execute(f"delete from cdks where code in ({delete_placeholders})", deletable)
        deleted = delete_cursor.rowcount
        c.commit()
    except Exception as exc:
        c.rollback()
        return JSONResponse({"ok": False, "message": str(exc)}, status_code=500)
    finally:
        c.close()

    blocked_count = len(blocked)
    missing_count = len(missing)
    parts = [f"已删除 {deleted} 个 CDK"]
    if blocked_count:
        parts.append(f"{blocked_count} 个状态不允许删除")
    if missing_count:
        parts.append(f"{missing_count} 个不存在")
    return {
        "ok": True,
        "message": "，".join(parts),
        "deleted": deleted,
        "blocked": blocked,
        "missing": missing,
    }


@app.post("/api/worker/stats")
async def api_worker_stats(request: Request):
    if not worker_authorized(request):
        return unauthorized_response()
    c = conn()
    try:
        run_order_maintenance(c)
        c.commit()
        cdk_status = {
            row["status"]: row["count"]
            for row in c.execute("select status, count(*) as count from cdks group by status")
        }
        order_status = {
            row["status"]: row["count"]
            for row in c.execute("select status, count(*) as count from orders group by status")
        }
        recent_orders = c.execute("select * from orders order by id desc limit 10").fetchall()
        return {
            "ok": True,
            "cdk_status": cdk_status,
            "order_status": order_status,
            "recent_orders": [order_summary_payload(row, include_account=False) for row in recent_orders],
        }
    finally:
        c.close()


@app.post("/query")
def query_legacy(code: str = Form(...)):
    c = conn()
    row = c.execute("select * from cdks where code=?", (code.strip(),)).fetchone()
    if not row:
        return JSONResponse({"ok": False, "message": "CDK 不存在"})
    order = c.execute("select * from orders where code=? order by id desc limit 1", (code.strip(),)).fetchone()
    return status_payload(row, order)


@app.post("/submit")
def submit_legacy(code: str = Form(...), account: str = Form(...)):
    return JSONResponse({"ok": False, "message": "请刷新页面后使用新版提交按钮"})


HTML = r"""
<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <link rel="icon" type="image/png" href="__SUPER_BRAND_ICON__">
  <title>CDK 充值提交</title>
  <style>
    :root {
      --bg: #f6f7fb;
      --panel: #ffffff;
      --text: #111827;
      --muted: #6b7280;
      --line: #e5e7eb;
      --primary: #2563eb;
      --primary-dark: #1d4ed8;
      --success: #059669;
      --warning: #d97706;
      --danger: #dc2626;
      --radius: 8px;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", Arial, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.55;
    }
    .wrap {
      width: min(960px, calc(100% - 32px));
      margin: 0 auto;
      padding: 36px 0 52px;
    }
    header {
      margin-bottom: 22px;
    }
    h1 {
      margin: 0 0 8px;
      font-size: clamp(28px, 5vw, 40px);
      letter-spacing: 0;
    }
    .lead {
      margin: 0;
      color: var(--muted);
      font-size: 15px;
    }
    .grid {
      display: grid;
      grid-template-columns: 1.2fr .8fr;
      gap: 16px;
      align-items: start;
    }
    .card {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: var(--radius);
      padding: 22px;
      box-shadow: 0 8px 24px rgba(15, 23, 42, .05);
    }
    h2 {
      margin: 0 0 14px;
      font-size: 22px;
    }
    label {
      display: block;
      margin: 16px 0 7px;
      font-weight: 650;
    }
    .hint {
      display: block;
      margin-top: 3px;
      color: var(--muted);
      font-size: 13px;
      font-weight: 400;
    }
    .json-guide {
      margin-top: 12px;
      padding: 12px 14px;
      border: 1px solid var(--line);
      border-radius: var(--radius);
      background: #f8fafc;
      font-size: 14px;
    }
    .json-guide strong {
      display: block;
      margin-bottom: 4px;
    }
    .json-guide ol {
      margin: 0;
      padding-left: 22px;
    }
    input, textarea {
      width: 100%;
      border: 1px solid #cbd5e1;
      border-radius: var(--radius);
      padding: 13px 14px;
      font: inherit;
      background: #fff;
      outline: none;
      transition: border-color .15s, box-shadow .15s;
    }
    textarea {
      min-height: 144px;
      resize: vertical;
    }
    input:focus, textarea:focus {
      border-color: var(--primary);
      box-shadow: 0 0 0 3px rgba(37, 99, 235, .12);
    }
    button {
      width: 100%;
      border: 0;
      border-radius: var(--radius);
      padding: 13px 16px;
      margin-top: 16px;
      font: inherit;
      font-weight: 700;
      color: #fff;
      background: var(--primary);
      cursor: pointer;
    }
    button:hover { background: var(--primary-dark); }
    button:disabled { opacity: .62; cursor: wait; }
    .secondary {
      background: #111827;
    }
    .secondary:hover {
      background: #030712;
    }
    .result {
      display: none;
      margin-top: 16px;
      padding: 13px 14px;
      border-radius: var(--radius);
      border: 1px solid var(--line);
      background: #f8fafc;
      white-space: pre-wrap;
    }
    .result.ok {
      display: block;
      border-color: rgba(5, 150, 105, .28);
      background: #ecfdf5;
      color: #064e3b;
    }
    .result.err {
      display: block;
      border-color: rgba(220, 38, 38, .28);
      background: #fef2f2;
      color: #7f1d1d;
    }
    .status-list {
      display: grid;
      gap: 10px;
      margin-top: 16px;
    }
    .status-row {
      display: flex;
      justify-content: space-between;
      gap: 12px;
      padding: 10px 0;
      border-bottom: 1px solid var(--line);
      color: var(--muted);
    }
    .status-row strong {
      color: var(--text);
      text-align: right;
      word-break: break-all;
    }
    .note {
      color: var(--muted);
      font-size: 14px;
    }
    .pill {
      display: inline-block;
      padding: 3px 9px;
      border-radius: 999px;
      background: #eef2ff;
      color: #3730a3;
      font-size: 13px;
      font-weight: 700;
    }
    .service-banner {
      margin: 0 0 16px;
      padding: 12px 14px;
      border: 1px solid var(--line);
      border-radius: var(--radius);
      background: #fff;
      color: var(--muted);
      font-weight: 650;
    }
    .service-banner.open {
      border-color: rgba(5, 150, 105, .28);
      background: #ecfdf5;
      color: #065f46;
    }
    .service-banner.closed {
      border-color: rgba(217, 119, 6, .32);
      background: #fffbeb;
      color: #92400e;
    }
    @media (max-width: 760px) {
      .wrap { width: min(100% - 22px, 960px); padding-top: 22px; }
      .grid { grid-template-columns: 1fr; }
      .card { padding: 18px; }
      h2 { font-size: 20px; }
      input, textarea, button { font-size: 16px; }
    }

    /* 2026 single-page submission flow */
    :root {
      --ink: #172033;
      --soft-ink: #536078;
      --brand: #6558e8;
      --brand-deep: #4c3fd0;
      --brand-soft: #f0efff;
      --mint: #1aa981;
      --mint-soft: #eafaf5;
      --amber-soft: #fff7e8;
      --rose-soft: #fff0f1;
      --surface: rgba(255, 255, 255, .92);
      --soft-surface: #f8f8fc;
      --shadow: 0 24px 70px rgba(42, 35, 109, .12);
      --radius-lg: 28px;
      --radius-md: 18px;
      --radius-sm: 13px;
    }
    body {
      min-height: 100vh;
      background:
        radial-gradient(circle at 12% 8%, rgba(125, 113, 247, .18), transparent 28rem),
        radial-gradient(circle at 88% 18%, rgba(55, 203, 164, .13), transparent 25rem),
        linear-gradient(180deg, #f8f7ff 0%, #f7f9fc 46%, #f4f7fa 100%);
      color: var(--ink);
    }
    body::before {
      content: "";
      position: fixed;
      inset: 0;
      pointer-events: none;
      opacity: .32;
      background-image: radial-gradient(rgba(64, 52, 151, .15) .7px, transparent .7px);
      background-size: 18px 18px;
      mask-image: linear-gradient(to bottom, #000, transparent 58%);
    }
    .app-shell {
      position: relative;
      width: min(1040px, calc(100% - 36px));
      margin: 0 auto;
      padding: 42px 0 58px;
    }
    .site-header {
      display: flex;
      align-items: flex-end;
      justify-content: space-between;
      gap: 26px;
      margin-bottom: 26px;
    }
    .brand-lockup {
      max-width: 680px;
    }
    .brand-heading {
      display: flex;
      align-items: center;
      gap: 16px;
    }
    .brand-logo {
      width: 64px;
      height: 64px;
      flex: 0 0 64px;
      object-fit: cover;
      border: 1px solid rgba(76, 63, 208, .12);
      border-radius: 16px;
      box-shadow: 0 10px 24px rgba(42, 35, 109, .12);
    }
    .eyebrow {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      margin-bottom: 12px;
      color: var(--brand-deep);
      font-size: 13px;
      font-weight: 800;
      letter-spacing: .1em;
      text-transform: uppercase;
    }
    .eyebrow::before {
      content: "";
      width: 24px;
      height: 3px;
      border-radius: 99px;
      background: linear-gradient(90deg, var(--brand), #9e91ff);
    }
    .site-header h1 {
      margin: 0;
      max-width: 620px;
      font-size: clamp(34px, 5.2vw, 58px);
      line-height: 1.06;
      letter-spacing: -.045em;
      color: #1d2340;
    }
    .site-header .lead {
      max-width: 580px;
      margin-top: 14px;
      color: var(--soft-ink);
      font-size: 16px;
    }
    .service-banner {
      flex: 0 0 auto;
      display: inline-flex;
      align-items: center;
      gap: 9px;
      max-width: 290px;
      margin: 0;
      padding: 11px 15px;
      border: 1px solid rgba(101, 88, 232, .16);
      border-radius: 999px;
      background: rgba(255, 255, 255, .7);
      box-shadow: 0 10px 26px rgba(38, 31, 99, .08);
      color: var(--soft-ink);
      font-size: 13px;
      font-weight: 750;
      backdrop-filter: blur(12px);
    }
    .service-banner::before {
      content: "";
      flex: 0 0 auto;
      width: 9px;
      height: 9px;
      border-radius: 50%;
      background: #c4a24d;
      box-shadow: 0 0 0 4px rgba(196, 162, 77, .13);
    }
    .service-banner.open {
      border-color: rgba(26, 169, 129, .18);
      background: rgba(239, 255, 249, .82);
      color: #14785e;
    }
    .service-banner.open::before {
      background: var(--mint);
      box-shadow: 0 0 0 4px rgba(26, 169, 129, .13);
    }
    .service-banner.closed {
      border-color: rgba(222, 147, 54, .22);
      background: rgba(255, 249, 235, .84);
      color: #96631f;
    }
    .workspace {
      overflow: hidden;
      border: 1px solid rgba(77, 62, 164, .11);
      border-radius: var(--radius-lg);
      background: var(--surface);
      box-shadow: var(--shadow);
      backdrop-filter: blur(18px);
    }
    .mode-tabs {
      display: flex;
      gap: 8px;
      padding: 10px;
      border-bottom: 1px solid rgba(73, 63, 128, .09);
      background: rgba(247, 247, 253, .84);
    }
    .mode-tabs button {
      width: auto;
      min-width: 138px;
      margin: 0;
      padding: 11px 18px;
      border: 1px solid transparent;
      border-radius: 12px;
      background: transparent;
      color: var(--soft-ink);
      font-size: 14px;
      font-weight: 760;
      box-shadow: none;
    }
    .mode-tabs button:hover {
      background: #fff;
      color: var(--ink);
    }
    .mode-tabs button[aria-selected="true"] {
      border-color: rgba(101, 88, 232, .13);
      background: #fff;
      color: var(--brand-deep);
      box-shadow: 0 5px 18px rgba(45, 37, 108, .08);
    }
    .mode-tabs button:focus-visible,
    .btn:focus-visible,
    .link-button:focus-visible {
      outline: 3px solid rgba(101, 88, 232, .24);
      outline-offset: 2px;
    }
    .workspace-body {
      padding: 30px clamp(22px, 5vw, 54px) 42px;
    }
    .flow-layout {
      display: grid;
      grid-template-columns: minmax(0, 1fr) 240px;
      gap: clamp(28px, 5vw, 58px);
      align-items: start;
    }
    .flow-main {
      min-width: 0;
    }
    .stepper {
      display: grid;
      gap: 8px;
      padding: 6px 0 0;
    }
    .step-item {
      position: relative;
      display: grid;
      grid-template-columns: 32px 1fr;
      gap: 12px;
      min-height: 76px;
      color: #8a92a5;
    }
    .step-item:not(:last-child)::after {
      content: "";
      position: absolute;
      left: 15px;
      top: 34px;
      width: 2px;
      height: 42px;
      background: #e5e7f0;
    }
    .step-index {
      position: relative;
      z-index: 1;
      display: grid;
      place-items: center;
      width: 32px;
      height: 32px;
      border: 1px solid #dfe2ea;
      border-radius: 50%;
      background: #fff;
      color: #8a92a5;
      font-size: 13px;
      font-weight: 800;
    }
    .step-copy {
      padding-top: 3px;
    }
    .step-copy strong,
    .step-copy small {
      display: block;
    }
    .step-copy strong {
      color: inherit;
      font-size: 14px;
    }
    .step-copy small {
      margin-top: 3px;
      color: #9aa1b0;
      font-size: 12px;
      line-height: 1.45;
    }
    .step-item.active {
      color: var(--brand-deep);
    }
    .step-item.active .step-index {
      border-color: var(--brand);
      background: var(--brand);
      color: #fff;
      box-shadow: 0 6px 16px rgba(101, 88, 232, .26);
    }
    .step-item.complete {
      color: #168464;
    }
    .step-item.complete .step-index {
      border-color: rgba(26, 169, 129, .22);
      background: var(--mint-soft);
      color: var(--mint);
    }
    .step-item.complete:not(:last-child)::after {
      background: rgba(26, 169, 129, .28);
    }
    .flow-panel[hidden],
    .mode-panel[hidden] {
      display: none !important;
    }
    .panel-kicker {
      margin: 0 0 7px;
      color: var(--brand-deep);
      font-size: 12px;
      font-weight: 820;
      letter-spacing: .09em;
      text-transform: uppercase;
    }
    .flow-panel h2,
    .query-heading h2 {
      margin: 0;
      color: #202640;
      font-size: clamp(24px, 4vw, 34px);
      line-height: 1.18;
      letter-spacing: -.025em;
    }
    .panel-description {
      margin: 10px 0 24px;
      color: var(--soft-ink);
      font-size: 14px;
    }
    .field-label {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin: 0 0 9px;
      color: #313950;
      font-size: 14px;
      font-weight: 760;
    }
    .field-label .optional {
      color: #939aaa;
      font-size: 12px;
      font-weight: 600;
    }
    .field {
      margin-top: 18px;
    }
    .field:first-of-type {
      margin-top: 0;
    }
    input, textarea {
      border-color: #d9dce7;
      border-radius: var(--radius-sm);
      color: var(--ink);
      background: #fff;
      box-shadow: 0 1px 0 rgba(22, 27, 48, .02);
    }
    input {
      min-height: 54px;
      padding: 14px 16px;
    }
    textarea {
      min-height: 190px;
      padding: 15px 16px;
      line-height: 1.55;
    }
    input::placeholder,
    textarea::placeholder {
      color: #a2a8b5;
    }
    input:focus,
    textarea:focus {
      border-color: var(--brand);
      box-shadow: 0 0 0 4px rgba(101, 88, 232, .1);
    }
    .field-help {
      display: flex;
      align-items: flex-start;
      gap: 8px;
      margin: 9px 1px 0;
      color: #778095;
      font-size: 12px;
    }
    .field-help::before {
      content: "i";
      display: grid;
      flex: 0 0 auto;
      place-items: center;
      width: 16px;
      height: 16px;
      margin-top: 1px;
      border-radius: 50%;
      background: #eef0f7;
      color: #727b91;
      font-size: 10px;
      font-weight: 850;
    }
    .actions {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 12px;
      margin-top: 24px;
    }
    .btn {
      display: inline-flex;
      width: auto;
      min-height: 50px;
      align-items: center;
      justify-content: center;
      gap: 8px;
      margin: 0;
      padding: 13px 22px;
      border: 1px solid transparent;
      border-radius: 13px;
      background: var(--brand);
      color: #fff;
      font-size: 14px;
      font-weight: 780;
      box-shadow: 0 10px 22px rgba(101, 88, 232, .2);
    }
    .btn:hover {
      transform: translateY(-1px);
      background: var(--brand-deep);
    }
    .btn:active {
      transform: translateY(0);
    }
    .btn:disabled {
      transform: none;
      cursor: not-allowed;
      box-shadow: none;
    }
    .btn.secondary {
      border-color: #dfe2eb;
      background: #fff;
      color: #485269;
      box-shadow: none;
    }
    .btn.secondary:hover {
      border-color: #c9cddd;
      background: #f8f8fb;
      color: #20273a;
    }
    .btn.subtle {
      border-color: transparent;
      background: var(--brand-soft);
      color: var(--brand-deep);
      box-shadow: none;
    }
    .link-button {
      width: auto;
      min-height: 42px;
      margin: 0;
      padding: 8px 4px;
      border: 0;
      background: transparent;
      color: var(--brand-deep);
      font-size: 13px;
      font-weight: 740;
      box-shadow: none;
    }
    .link-button:hover {
      background: transparent;
      color: #3025af;
      text-decoration: underline;
    }
    .result {
      margin-top: 16px;
      border-radius: 13px;
      font-size: 13px;
      white-space: normal;
    }
    .result.ok {
      border-color: rgba(26, 169, 129, .2);
      background: var(--mint-soft);
      color: #126b54;
    }
    .result.err {
      border-color: rgba(211, 76, 86, .2);
      background: var(--rose-soft);
      color: #a03642;
    }
    .json-guide {
      position: relative;
      margin: 0 0 18px;
      padding: 18px 18px 16px 46px;
      border: 1px solid rgba(101, 88, 232, .13);
      border-radius: 16px;
      background: linear-gradient(145deg, #f6f5ff, #fbfbff);
      color: #586177;
      font-size: 13px;
    }
    .json-guide::before {
      content: "?";
      position: absolute;
      top: 17px;
      left: 17px;
      display: grid;
      place-items: center;
      width: 22px;
      height: 22px;
      border-radius: 7px;
      background: var(--brand);
      color: #fff;
      font-size: 12px;
      font-weight: 850;
      box-shadow: 0 5px 12px rgba(101, 88, 232, .22);
    }
    .json-guide strong {
      margin-bottom: 7px;
      color: #343c57;
      font-size: 14px;
    }
    .json-guide ol {
      display: grid;
      gap: 5px;
      margin: 0;
      padding-left: 19px;
    }
    .json-guide a {
      color: var(--brand-deep);
      font-weight: 700;
    }
    .privacy-row {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin: -6px 0 17px;
    }
    .privacy-chip {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 6px 9px;
      border-radius: 999px;
      background: #f1f3f7;
      color: #70798d;
      font-size: 11px;
      font-weight: 690;
    }
    .privacy-chip::before {
      content: "";
      width: 6px;
      height: 6px;
      border-radius: 50%;
      background: var(--mint);
    }
    .account-preview {
      display: grid;
      grid-template-columns: 52px minmax(0, 1fr);
      gap: 15px;
      align-items: center;
      padding: 18px;
      border: 1px solid rgba(76, 63, 208, .12);
      border-radius: 17px;
      background: linear-gradient(145deg, #fafaff, #f5f4ff);
    }
    .account-avatar {
      display: grid;
      place-items: center;
      width: 52px;
      height: 52px;
      border-radius: 16px;
      background: linear-gradient(145deg, #7267ed, #4b3ecc);
      color: #fff;
      font-size: 19px;
      font-weight: 820;
      box-shadow: 0 9px 20px rgba(82, 68, 201, .2);
    }
    .account-preview h3 {
      overflow: hidden;
      margin: 0;
      color: #222943;
      font-size: 17px;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .account-preview p {
      overflow: hidden;
      margin: 3px 0 0;
      color: #737c91;
      font-size: 13px;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .review-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 10px;
      margin-top: 12px;
    }
    .review-item {
      min-width: 0;
      padding: 13px 14px;
      border: 1px solid #e6e8ef;
      border-radius: 13px;
      background: #fff;
    }
    .review-item span,
    .review-item strong {
      display: block;
    }
    .review-item span {
      margin-bottom: 5px;
      color: #8a92a3;
      font-size: 11px;
    }
    .review-item strong {
      overflow: hidden;
      color: #343b50;
      font-size: 13px;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .confirm-note {
      margin-top: 16px;
      padding: 12px 14px;
      border-radius: 12px;
      background: var(--amber-soft);
      color: #8b6328;
      font-size: 12px;
    }
    .success-panel {
      text-align: center;
    }
    .success-mark {
      display: grid;
      place-items: center;
      width: 68px;
      height: 68px;
      margin: 0 auto 18px;
      border-radius: 22px;
      background: var(--mint-soft);
      color: var(--mint);
      font-size: 30px;
      font-weight: 850;
      box-shadow: 0 12px 28px rgba(26, 169, 129, .13);
    }
    .success-panel .panel-description {
      max-width: 470px;
      margin-right: auto;
      margin-left: auto;
    }
    .success-summary {
      display: grid;
      gap: 8px;
      max-width: 500px;
      margin: 22px auto 0;
      padding: 16px;
      border-radius: 16px;
      background: var(--soft-surface);
      text-align: left;
    }
    .success-summary .status-row {
      padding: 6px 0;
    }
    .success-panel .actions {
      justify-content: center;
    }
    .query-heading {
      display: flex;
      align-items: flex-end;
      justify-content: space-between;
      gap: 20px;
      margin-bottom: 24px;
    }
    .query-heading .panel-description {
      margin-bottom: 0;
    }
    .query-form-row {
      display: grid;
      grid-template-columns: minmax(0, 1fr) auto;
      gap: 10px;
    }
    .query-session-field {
      display: grid;
      gap: 8px;
      margin-top: 14px;
    }
    .query-session-field textarea {
      min-height: 132px;
      resize: vertical;
    }
    .query-form-row .btn {
      min-width: 122px;
    }
    .query-card {
      display: none;
      margin-top: 20px;
      overflow: hidden;
      border: 1px solid #e3e5ed;
      border-radius: 18px;
      background: #fff;
    }
    .query-card.visible {
      display: block;
    }
    .query-card-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      padding: 18px 20px;
      border-bottom: 1px solid #eceef3;
      background: #fafafd;
    }
    .query-card-head strong {
      color: #2b3248;
      font-size: 15px;
    }
    .status-badge {
      display: inline-flex;
      align-items: center;
      padding: 6px 10px;
      border-radius: 999px;
      background: var(--brand-soft);
      color: var(--brand-deep);
      font-size: 11px;
      font-weight: 800;
    }
    .status-badge.available,
    .status-badge.success {
      background: var(--mint-soft);
      color: #14785e;
    }
    .status-badge.failed,
    .status-badge.manual_required {
      background: var(--rose-soft);
      color: #a23c47;
    }
    .query-details {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 0;
      padding: 8px 20px;
    }
    .query-detail {
      min-width: 0;
      padding: 13px 0;
      border-bottom: 1px solid #eef0f4;
    }
    .query-detail:nth-child(odd) {
      padding-right: 18px;
    }
    .query-detail:nth-child(even) {
      padding-left: 18px;
      border-left: 1px solid #eef0f4;
    }
    .query-detail span,
    .query-detail strong {
      display: block;
    }
    .query-detail span {
      margin-bottom: 5px;
      color: #8c94a4;
      font-size: 11px;
    }
    .query-detail strong {
      overflow-wrap: anywhere;
      color: #343b50;
      font-size: 13px;
    }
    .query-message {
      margin: 10px 20px 18px;
      padding: 12px 14px;
      border-radius: 12px;
      background: var(--soft-surface);
      color: #657086;
      font-size: 12px;
    }
    .query-actions {
      display: none;
      padding: 0 20px 20px;
    }
    .query-actions.visible {
      display: flex;
    }
    .footer-note {
      margin: 18px 0 0;
      color: #8a91a1;
      font-size: 11px;
      text-align: center;
    }
    @media (max-width: 800px) {
      .app-shell {
        width: min(100% - 22px, 1040px);
        padding-top: 24px;
      }
      .site-header {
        display: block;
      }
      .site-header h1 {
        font-size: clamp(32px, 10vw, 46px);
      }
      .service-banner {
        max-width: none;
        margin-top: 18px;
      }
      .flow-layout {
        grid-template-columns: 1fr;
      }
      .stepper {
        order: -1;
        grid-template-columns: repeat(3, minmax(0, 1fr));
        margin-bottom: 2px;
      }
      .step-item {
        display: block;
        min-height: auto;
        text-align: center;
      }
      .step-item:not(:last-child)::after {
        left: calc(50% + 18px);
        top: 15px;
        width: calc(100% - 36px);
        height: 2px;
      }
      .step-index {
        margin: 0 auto 7px;
      }
      .step-copy {
        padding: 0;
      }
      .step-copy small {
        display: none;
      }
    }
    @media (max-width: 560px) {
      .app-shell {
        width: min(100% - 14px, 1040px);
        padding: 17px 0 30px;
      }
      .workspace {
        border-radius: 22px;
      }
      .brand-heading {
        gap: 12px;
      }
      .brand-logo {
        width: 48px;
        height: 48px;
        flex-basis: 48px;
        border-radius: 12px;
      }
      .mode-tabs {
        padding: 7px;
      }
      .mode-tabs button {
        flex: 1 1 0;
        min-width: 0;
        padding: 10px 9px;
      }
      .workspace-body {
        padding: 24px 17px 30px;
      }
      .actions,
      .query-form-row {
        grid-template-columns: 1fr;
      }
      .actions {
        display: grid;
      }
      .btn,
      .link-button {
        width: 100%;
      }
      .review-grid,
      .query-details {
        grid-template-columns: 1fr;
      }
      .query-detail:nth-child(odd),
      .query-detail:nth-child(even) {
        padding-right: 0;
        padding-left: 0;
        border-left: 0;
      }
      .query-heading {
        display: block;
      }
      .query-card-head {
        align-items: flex-start;
      }
      .account-preview {
        grid-template-columns: 44px minmax(0, 1fr);
      }
      .account-avatar {
        width: 44px;
        height: 44px;
        border-radius: 14px;
      }
    }
  </style>
</head>
<body>
  <main class="app-shell">
    <header class="site-header">
      <div class="brand-lockup">
        <div class="brand-heading">
          <img class="brand-logo" src="__SUPER_BRAND_ICON__" alt="super 商店">
          <div>
            <div class="eyebrow">Secure recharge</div>
            <h1>充值，更简单一点</h1>
          </div>
        </div>
        <p class="lead">三步完成资料提交，全程停留在当前页面。提交后可随时使用 CDK 查询处理进度。</p>
      </div>
      <div id="serviceBanner" class="service-banner closed" role="status" aria-live="polite">系统维护中</div>
    </header>

    <section class="workspace" aria-label="CDK 充值服务">
      <nav class="mode-tabs" role="tablist" aria-label="服务类型">
        <button id="submitTab" type="button" role="tab" aria-selected="true" aria-controls="submitPanel">提交充值</button>
        <button id="queryTab" type="button" role="tab" aria-selected="false" aria-controls="queryPanel">查询进度</button>
      </nav>

      <div class="workspace-body">
        <section id="submitPanel" class="mode-panel" role="tabpanel" aria-labelledby="submitTab">
          <div class="flow-layout">
            <div class="flow-main">
              <section id="stepOnePanel" class="flow-panel" data-step-panel="1">
                <p class="panel-kicker">Step 01</p>
                <h2>先验证你的 CDK</h2>
                <p class="panel-description">系统会先确认 CDK 是否存在且尚未使用，验证过程不会消耗 CDK。</p>
                <form id="cdkForm" novalidate>
                  <div class="field">
                    <label class="field-label" for="submitCode">CDK 兑换码</label>
                    <input
                      id="submitCode"
                      autocomplete="off"
                      autocapitalize="characters"
                      spellcheck="false"
                      placeholder="例如：SSAB12CD34EF56GH78JKL"
                      maxlength="21"
                      required
                    >
                    <div class="field-help">共 21 位，以大写 SS 开头，后 19 位由大写字母和数字组成。</div>
                  </div>
                  <div class="actions">
                    <button id="validateCodeBtn" class="btn" type="submit" disabled>验证 CDK，继续</button>
                    <button id="queryFromSubmitBtn" class="link-button" type="button">我只想查询处理进度</button>
                  </div>
                </form>
                <div id="cdkResult" class="result" role="status" aria-live="polite"></div>
              </section>

              <section id="stepTwoPanel" class="flow-panel" data-step-panel="2" hidden>
                <p class="panel-kicker">Step 02</p>
                <h2>粘贴 Session 数据</h2>
                <p class="panel-description">请确保复制的是准备充值的那个 ChatGPT 账号，下一步会展示账号信息供你核对。</p>
                <!-- JSON_DATA_GUIDE -->
                <div class="privacy-row" aria-label="数据说明">
                  <span class="privacy-chip">仅用于本次账号处理</span>
                  <span class="privacy-chip">不会在页面公开展示</span>
                </div>
                <form id="sessionForm" novalidate>
                  <div class="field">
                    <label class="field-label" for="accountData">
                      Session JSON
                      <span class="optional">完整粘贴，不要删减</span>
                    </label>
                    <textarea
                      id="accountData"
                      placeholder='粘贴从 /api/auth/session 页面复制的完整 JSON 数据'
                      required
                    ></textarea>
                  </div>
                  <div class="actions">
                    <button id="sessionNextBtn" class="btn" type="submit">下一步</button>
                    <button id="backToCodeBtn" class="btn secondary" type="button">返回修改 CDK</button>
                  </div>
                </form>
                <div id="sessionResult" class="result" role="status" aria-live="polite"></div>
              </section>

              <section id="stepThreePanel" class="flow-panel" data-step-panel="3" hidden>
                <p class="panel-kicker">Step 03</p>
                <h2>确认充值账号</h2>
                <p class="panel-description">提交前请核对账户名称、邮箱和当前套餐，确认这是你准备处理的账号。</p>
                <div class="account-preview">
                  <div id="accountAvatar" class="account-avatar" aria-hidden="true">A</div>
                  <div>
                    <h3 id="reviewAccountName">-</h3>
                    <p id="reviewAccountEmail">-</p>
                  </div>
                </div>
                <div class="review-grid">
                  <div class="review-item">
                    <span>当前套餐</span>
                    <strong id="reviewAccountPlan">-</strong>
                  </div>
                  <div class="review-item">
                    <span>本次使用 CDK</span>
                    <strong id="reviewCode">-</strong>
                  </div>
                </div>
                <div class="confirm-note">点击提交即表示你已确认以上账号无误。提交后 CDK 将进入处理队列，不能再次使用。</div>
                <div class="actions">
                  <button id="confirmSubmitBtn" class="btn" type="button" disabled>确认无误，提交处理</button>
                  <button id="backToSessionBtn" class="btn secondary" type="button">返回修改 Session</button>
                </div>
                <div id="submitResult" class="result" role="status" aria-live="polite"></div>
              </section>

              <section id="successPanel" class="flow-panel success-panel" data-step-panel="success" hidden>
                <div class="success-mark" aria-hidden="true">✓</div>
                <p class="panel-kicker">Submitted</p>
                <h2>资料已经提交</h2>
                <p class="panel-description">订单已进入处理队列。请保存好 CDK，之后可用它查看处理状态和完成时间。</p>
                <div class="success-summary">
                  <div class="status-row"><span>CDK</span><strong id="successCode">-</strong></div>
                  <div class="status-row"><span>处理账号</span><strong id="successAccount">-</strong></div>
                  <div class="status-row"><span>提交时间</span><strong id="successTime">-</strong></div>
                </div>
                <div class="actions">
                  <button id="checkSubmittedBtn" class="btn" type="button">查询这笔进度</button>
                  <button id="startAnotherBtn" class="btn secondary" type="button">提交另一张 CDK</button>
                </div>
              </section>
            </div>

            <aside class="stepper" aria-label="提交步骤">
              <div class="step-item active" data-step-indicator="1">
                <span class="step-index">1</span>
                <span class="step-copy"><strong>验证 CDK</strong><small>确认兑换码可用</small></span>
              </div>
              <div class="step-item" data-step-indicator="2">
                <span class="step-index">2</span>
                <span class="step-copy"><strong>填写 Session</strong><small>读取账号资料</small></span>
              </div>
              <div class="step-item" data-step-indicator="3">
                <span class="step-index">3</span>
                <span class="step-copy"><strong>核对并提交</strong><small>进入处理队列</small></span>
              </div>
            </aside>
          </div>
        </section>

        <section id="queryPanel" class="mode-panel" role="tabpanel" aria-labelledby="queryTab" hidden>
          <div class="query-heading">
            <div>
              <p class="panel-kicker">Track status</p>
              <h2>查询 CDK 状态</h2>
              <p class="panel-description">只需使用原 CDK 查询处理结果；查询功能不受系统维护影响。</p>
            </div>
          </div>
          <form id="queryForm" novalidate>
            <label class="field-label" for="queryCode">CDK 兑换码</label>
             <div class="query-form-row">
              <input
                id="queryCode"
                autocomplete="off"
                autocapitalize="characters"
                spellcheck="false"
                placeholder="输入 21 位 CDK"
                maxlength="21"
                required
              >
               <button id="queryBtn" class="btn" type="submit">查询状态</button>
             </div>
           </form>
          <div id="queryResult" class="result" role="status" aria-live="polite"></div>
          <article id="queryCard" class="query-card" aria-live="polite">
            <header class="query-card-head">
              <strong id="queryCardCode">-</strong>
              <span id="queryStatusBadge" class="status-badge">-</span>
            </header>
            <div id="queryDetails" class="query-details"></div>
            <div id="queryMessage" class="query-message"></div>
            <div id="queryActions" class="query-actions">
              <button id="useQueriedCodeBtn" class="btn subtle" type="button">使用此 CDK 提交</button>
            </div>
          </article>
        </section>
      </div>
    </section>
    <p class="footer-note">请勿向他人公开 Session 数据或 CDK；遇到异常时请保留 CDK 以便查询。</p>
  </main>

  <script>
    const cdkPattern = /^SS[A-Z0-9]{19}$/;
    const requiredCustomerStart = '{"WARNING_BANNER":"!!!!!!!!!!!!!!!!!!!!';
    const requiredCustomerEnd = '{"light_account":{"fetched":false}}}';
    const requiredCustomerKeys = ['"id"', '"email"', '"idp"'];
    let submissionsEnabled = false;
    let submissionStatusMessage = "系统维护中";
    let serviceStatusRefreshPromise = null;
    let currentStep = 1;
    let selectedCode = "";
    let selectedSession = "";
    let selectedPreview = null;
    let selectedSessionProof = "";
    let selectedAccountEligible = false;

    function syncSubmissionActions() {
      document.getElementById("validateCodeBtn").disabled = !submissionsEnabled;
      document.getElementById("sessionNextBtn").disabled = !submissionsEnabled;
      document.getElementById("confirmSubmitBtn").disabled =
        !submissionsEnabled || !selectedAccountEligible || !selectedSessionProof;
    }

    function applyServiceStatus(data) {
      submissionsEnabled = Boolean(data && data.submissions_enabled);
      submissionStatusMessage = data?.message || (submissionsEnabled ? "当前可以提交 CDK" : "系统维护中");
      const banner = document.getElementById("serviceBanner");
      banner.className = "service-banner " + (submissionsEnabled ? "open" : "closed");
      banner.textContent = submissionStatusMessage;
      syncSubmissionActions();
    }

    function refreshServiceStatus() {
      if (serviceStatusRefreshPromise) return serviceStatusRefreshPromise;
      serviceStatusRefreshPromise = (async () => {
        try {
          const res = await fetch("/api/service-status", {cache: "no-store"});
          const data = await res.json();
          if (!res.ok || data.ok === false) throw new Error(data.message || "无法读取提交状态");
          applyServiceStatus(data);
        } catch (_) {
          applyServiceStatus({submissions_enabled: false, message: "系统维护中"});
        } finally {
          serviceStatusRefreshPromise = null;
        }
      })();
      return serviceStatusRefreshPromise;
    }

    function validateCdk(code) {
      const s = code.trim();
      if (!s) return "CDK 格式出错：请输入 CDK";
      if (s.length !== 21) return "CDK 格式出错：必须是 21 位字符";
      if (!s.startsWith("SS")) return "CDK 格式出错：必须以 SS 开头";
      if (!cdkPattern.test(s)) return "CDK 格式出错：SS 后面只能包含数字和大写字母";
      const body = s.slice(2);
      if (!/[A-Z]/.test(body)) return "CDK 格式出错：CDK 中必须包含大写字母";
      if (!/\d/.test(body)) return "CDK 格式出错：CDK 中必须包含数字";
      return "";
    }

    function validateCustomerData(text) {
      const s = text.trim();
      if (!s) return "备注/客户数据格式出错：请粘贴完整客户数据";
      const compact = s.replace(/\s+/g, "");
      if (!compact.startsWith(requiredCustomerStart)) {
        return '备注/客户数据格式出错：开头必须是 {"WARNING_BANNER":"!!!!!!!!!!!!!!!!!!!!';
      }
      const missing = requiredCustomerKeys.filter((key) => !s.includes(key));
      if (missing.length) return "备注/客户数据格式出错：缺少字段 " + missing.join("、");
      if (!compact.endsWith(requiredCustomerEnd)) {
        return '备注/客户数据格式出错：结尾必须包含 {"light_account":{"fetched":false}}}';
      }
      const emailMatch = s.match(/"email"\s*:\s*"([^"]+)"/);
      if (!emailMatch || !emailMatch[1].includes("@")) {
        return '备注/客户数据格式出错："email" 字段不存在或邮箱格式不正确';
      }
      try { JSON.parse(s); } catch (_) {
        return "备注/客户数据格式出错：整体内容不是合法 JSON，请检查是否少了逗号、引号或括号";
      }
      return "";
    }

    function firstText(...values) {
      for (const value of values) {
        if (typeof value === "string" || typeof value === "number") {
          const text = String(value).trim();
          if (text) return text;
        }
      }
      return "";
    }

    function planLabel(value) {
      const raw = firstText(value);
      const normalized = raw.toLowerCase().replace(/[_-]+/g, " ").trim();
      const labels = {
        "free": "免费版",
        "chatgpt free": "免费版",
        "go": "ChatGPT Go",
        "chatgpt go": "ChatGPT Go",
        "plus": "ChatGPT Plus",
        "chatgpt plus": "ChatGPT Plus",
        "pro": "ChatGPT Pro",
        "chatgpt pro": "ChatGPT Pro",
        "team": "ChatGPT Team",
        "business": "ChatGPT Business",
        "chatgpt business": "ChatGPT Business",
        "enterprise": "ChatGPT Enterprise"
      };
      return labels[normalized] || raw;
    }

    function customerPreview(text) {
      const payload = JSON.parse(text);
      const user = payload?.user && typeof payload.user === "object" ? payload.user : {};
      const account = payload?.account && typeof payload.account === "object" ? payload.account : {};
      const subscription = payload?.subscription && typeof payload.subscription === "object" ? payload.subscription : {};
      const emailMatch = text.match(/"email"\s*:\s*"([^"]+)"/);
      const email = firstText(user.email, payload.email, account.email, emailMatch?.[1]);
      const name = firstText(user.name, payload.name, account.name, user.username, payload.username, email) || "未提供名称";
      const rawPlan = firstText(
        account.plan_type,
        account.planType,
        account.plan,
        account.subscription_plan,
        account.subscriptionPlan,
        subscription.plan,
        subscription.plan_type,
        subscription.planType,
        user.plan_type,
        user.planType,
        payload.plan_type,
        payload.planType
      );
      let plan = planLabel(rawPlan);
      const active = firstText(
        account.has_active_subscription,
        account.hasActiveSubscription,
        subscription.active
      ).toLowerCase();
      if (!plan && ["true", "1", "yes"].includes(active)) plan = "已有有效订阅";
      return {
        accountName: name,
        email,
        accountPlan: plan || "未识别，请人工核对"
      };
    }

    function safe(value) {
      return String(value || "-")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#039;");
    }

    function show(el, type, message) {
      el.className = "result " + type;
      el.textContent = message;
    }

    function clearMessage(el) {
      el.className = "result";
      el.textContent = "";
    }

    function normalizeCodeInput(input) {
      input.value = input.value.replace(/\s+/g, "").toUpperCase().slice(0, 21);
    }

    function setBusy(button, busy, busyText) {
      if (!button.dataset.idleText) button.dataset.idleText = button.textContent;
      button.disabled = busy;
      button.textContent = busy ? busyText : button.dataset.idleText;
      if (!busy) syncSubmissionActions();
    }

    function setMode(mode) {
      const isSubmit = mode === "submit";
      document.getElementById("submitTab").setAttribute("aria-selected", String(isSubmit));
      document.getElementById("queryTab").setAttribute("aria-selected", String(!isSubmit));
      document.getElementById("submitPanel").hidden = !isSubmit;
      document.getElementById("queryPanel").hidden = isSubmit;
      if (isSubmit) {
        const focusTarget = currentStep === 1
          ? document.getElementById("submitCode")
          : currentStep === 2
            ? document.getElementById("accountData")
            : null;
        focusTarget?.focus({preventScroll: true});
      } else {
        document.getElementById("queryCode").focus({preventScroll: true});
      }
    }

    function setStep(step) {
      currentStep = step;
      document.querySelectorAll("[data-step-panel]").forEach((panel) => {
        panel.hidden = String(panel.dataset.stepPanel) !== String(step);
      });
      document.querySelectorAll("[data-step-indicator]").forEach((item) => {
        const number = Number(item.dataset.stepIndicator);
        item.classList.toggle("active", step !== "success" && number === Number(step));
        item.classList.toggle("complete", step === "success" || number < Number(step));
        const index = item.querySelector(".step-index");
        index.textContent = item.classList.contains("complete") ? "✓" : String(number);
      });
    }

    function resetSubmission() {
      selectedCode = "";
      selectedSession = "";
      selectedPreview = null;
      selectedSessionProof = "";
      selectedAccountEligible = false;
      syncSubmissionActions();
      document.getElementById("submitCode").value = "";
      document.getElementById("accountData").value = "";
      ["cdkResult", "sessionResult", "submitResult"].forEach((id) => {
        clearMessage(document.getElementById(id));
      });
      setStep(1);
      setMode("submit");
      document.getElementById("submitCode").focus();
    }

    function populateReview(preview) {
      const name = preview.accountName || preview.email || "未提供名称";
      document.getElementById("reviewAccountName").textContent = name;
      document.getElementById("reviewAccountEmail").textContent = preview.email || "未识别邮箱";
      document.getElementById("reviewAccountPlan").textContent = preview.accountPlan || "未识别，请人工核对";
      document.getElementById("reviewCode").textContent = selectedCode;
      const initial = Array.from(name.trim())[0] || "A";
      document.getElementById("accountAvatar").textContent = initial.toUpperCase();
    }

    async function post(url, payload) {
      const res = await fetch(url, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(payload)
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        const error = new Error(data.message || "请求失败，请稍后重试");
        error.payload = data;
        error.status = res.status;
        throw error;
      }
      return data;
    }

    async function validateCodeForSubmission() {
      const input = document.getElementById("submitCode");
      normalizeCodeInput(input);
      const code = input.value.trim();
      const result = document.getElementById("cdkResult");
      const button = document.getElementById("validateCodeBtn");
      clearMessage(result);
      await refreshServiceStatus();
      if (!submissionsEnabled) {
        show(result, "err", submissionStatusMessage);
        return;
      }
      const error = validateCdk(code);
      if (error) {
        show(result, "err", error);
        return;
      }
      setBusy(button, true, "正在验证...");
      try {
        const data = await post("/api/query", {code});
        if (data.unused !== true) {
          document.getElementById("queryCode").value = code;
          show(result, "err", "该 CDK 不可继续提交；如已提交，请使用该 CDK 查询处理进度。");
          return;
        }
        selectedCode = code;
        selectedSession = "";
        selectedPreview = null;
        selectedSessionProof = "";
        selectedAccountEligible = false;
        syncSubmissionActions();
        show(result, "ok", "CDK 验证通过，尚未消耗。");
        setStep(2);
        document.getElementById("accountData").focus();
      } catch (error) {
        show(result, "err", error.message);
      } finally {
        setBusy(button, false, "");
      }
    }

    async function submitFinalOrder() {
      const result = document.getElementById("submitResult");
      const button = document.getElementById("confirmSubmitBtn");
      clearMessage(result);
      await refreshServiceStatus();
      if (!submissionsEnabled) {
        show(result, "err", submissionStatusMessage);
        return;
      }
      if (!selectedAccountEligible || !selectedSessionProof) {
        show(result, "err", "仅 ChatGPT Default（免费版）账户可以充值，请返回重新校验 Session。");
        syncSubmissionActions();
        return;
      }
      if (!selectedCode || !selectedSession || !selectedPreview) {
        show(result, "err", "页面数据不完整，请返回重新验证 CDK 和 Session。");
        return;
      }
      setBusy(button, true, "正在安全提交...");
      try {
        await post("/api/submit", {
          session_validation_token: selectedSessionProof
        });
        document.getElementById("successCode").textContent = selectedCode;
        document.getElementById("successAccount").textContent = selectedPreview.accountName;
        document.getElementById("successTime").textContent = new Date().toLocaleString("zh-CN", {hour12: false});
        document.getElementById("queryCode").value = selectedCode;
        setStep("success");
      } catch (error) {
        show(result, "err", error.message);
      } finally {
        setBusy(button, false, "");
      }
    }

    function queryDetail(label, value) {
      return `<div class="query-detail"><span>${safe(label)}</span><strong>${safe(value)}</strong></div>`;
    }

    function renderQueryStatus(data) {
      const card = document.getElementById("queryCard");
      const badge = document.getElementById("queryStatusBadge");
      document.getElementById("queryCardCode").textContent = document.getElementById("queryCode").value.trim() || "-";
      badge.textContent = data.status_label || "-";
      badge.className = "status-badge " + (data.status || "");

      const plan = data.account_plan || "未识别";
      document.getElementById("queryDetails").innerHTML = [
        queryDetail("处理状态", data.status_label),
        queryDetail("账户邮箱", data.email || "未识别"),
        queryDetail("账户套餐", plan)
      ].join("");

      let message = data.message || "";
      if (!message) message = "订单正在处理，请稍后查询。";
      document.getElementById("queryMessage").textContent = message;

      const actions = document.getElementById("queryActions");
      actions.classList.remove("visible");
      card.classList.add("visible");
    }

    async function runQuery() {
      const input = document.getElementById("queryCode");
      normalizeCodeInput(input);
      const code = input.value.trim();
      const result = document.getElementById("queryResult");
      const card = document.getElementById("queryCard");
      const button = document.getElementById("queryBtn");
      clearMessage(result);
      card.classList.remove("visible");
      const error = validateCdk(code);
      if (error) {
        show(result, "err", error);
        return;
      }
      setBusy(button, true, "查询中...");
      try {
        const data = await post("/api/order-query", {code});
        renderQueryStatus(data);
      } catch (error) {
        show(result, "err", error.message);
      } finally {
        setBusy(button, false, "");
      }
    }

    document.getElementById("submitTab").addEventListener("click", () => setMode("submit"));
    document.getElementById("queryTab").addEventListener("click", () => setMode("query"));

    document.getElementById("submitCode").addEventListener("input", (event) => {
      normalizeCodeInput(event.currentTarget);
      clearMessage(document.getElementById("cdkResult"));
    });
    document.getElementById("queryCode").addEventListener("input", (event) => {
      normalizeCodeInput(event.currentTarget);
      clearMessage(document.getElementById("queryResult"));
      document.getElementById("queryCard").classList.remove("visible");
    });
    document.getElementById("cdkForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      await validateCodeForSubmission();
    });

    document.getElementById("accountData").addEventListener("input", () => {
      selectedSession = "";
      selectedPreview = null;
      selectedSessionProof = "";
      selectedAccountEligible = false;
      syncSubmissionActions();
      clearMessage(document.getElementById("sessionResult"));
    });

    document.getElementById("sessionForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      const text = document.getElementById("accountData").value;
      const result = document.getElementById("sessionResult");
      const button = document.getElementById("sessionNextBtn");
      clearMessage(result);
      await refreshServiceStatus();
      if (!submissionsEnabled) {
        show(result, "err", submissionStatusMessage);
        return;
      }
      const error = validateCustomerData(text);
      if (error) {
        show(result, "err", "Session JSON 码错误，请重新提交。");
        return;
      }
      setBusy(button, true, "正在校验 Session...");
      try {
        const normalizedSession = text.trim();
        const data = await post("/api/session-preview", {
          code: selectedCode,
          account: normalizedSession
        });
        if (data.can_submit !== true) {
          selectedSession = "";
          selectedPreview = null;
          selectedSessionProof = "";
          selectedAccountEligible = false;
          syncSubmissionActions();
          const plan = data.account_plan || "未识别";
          show(result, "err", `当前账户套餐为“${plan}”，仅 ChatGPT Default（免费版）账户可以充值。`);
          return;
        }
        if (typeof data.validation_token !== "string" || !data.validation_token.trim()) {
          throw new Error("暂时无法确认 Session 校验结果，请稍后重试。");
        }
        selectedSession = normalizedSession;
        selectedSessionProof = data.validation_token.trim();
        selectedAccountEligible = true;
        selectedPreview = {
          accountName: data.account_name || "未识别",
          email: data.email || "未识别",
          accountPlan: "ChatGPT Default（免费版）"
        };
        populateReview(selectedPreview);
        syncSubmissionActions();
        setStep(3);
      } catch (error) {
        selectedSession = "";
        selectedPreview = null;
        selectedSessionProof = "";
        selectedAccountEligible = false;
        syncSubmissionActions();
        show(result, "err", error.message || "Session JSON 码错误，请重新提交。");
      } finally {
        setBusy(button, false, "");
      }
    });

    document.getElementById("backToCodeBtn").addEventListener("click", () => {
      setStep(1);
      document.getElementById("submitCode").focus();
    });
    document.getElementById("backToSessionBtn").addEventListener("click", () => {
      setStep(2);
      document.getElementById("accountData").focus();
    });
    document.getElementById("confirmSubmitBtn").addEventListener("click", submitFinalOrder);

    document.getElementById("queryFromSubmitBtn").addEventListener("click", () => {
      const code = document.getElementById("submitCode").value.trim();
      if (code) document.getElementById("queryCode").value = code;
      setMode("query");
    });

    document.getElementById("queryForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      await runQuery();
    });

    document.getElementById("useQueriedCodeBtn").addEventListener("click", () => {
      const code = document.getElementById("queryCode").value.trim();
      document.getElementById("submitCode").value = code;
      selectedCode = code;
      setMode("submit");
      setStep(2);
      document.getElementById("accountData").focus();
    });

    document.getElementById("checkSubmittedBtn").addEventListener("click", async () => {
      setMode("query");
      await runQuery();
    });

    document.getElementById("startAnotherBtn").addEventListener("click", resetSubmission);

    refreshServiceStatus();
    window.addEventListener("pageshow", refreshServiceStatus);
    window.addEventListener("focus", refreshServiceStatus);
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") refreshServiceStatus();
    });
  </script>
</body>
</html>
"""
