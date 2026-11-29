"""Admission for search and news clients shared by the batch and serverless apps."""

# Neither client has verifiable prepaid-only funds or a reservation against the
# common UTC-month budget. Credentials and post-response estimates cannot admit
# a request. Keep these holds in source so a runtime flag cannot enable spending.
def billing_hold(provider: str) -> str:
    if provider == "perplexity":
        return "Perplexity 검색의 선결제 잔액·자동충전 차단 및 승인 예산 배정이 미확인입니다."
    if provider == "newsapi":
        return "NewsAPI 운영 요금제의 초과청구 차단 및 승인 예산 배정이 미확인입니다."
    raise ValueError("No billing policy for provider")
