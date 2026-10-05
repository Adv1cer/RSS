# Google News RSS Resolver

Python HTTP service สำหรับค้น Google News RSS และแปลงลิงก์ Google News เป็น URL ของบทความต้นฉบับ เพื่อให้ Agentflow ส่งต่อเข้า Web Scraping node ได้ โดยไม่ต้องติดตั้ง package ใดใน Agentflow

โปรเจกต์นี้ใช้ Python standard library ล้วน จึงไม่ต้อง `pip install` และมีสอง endpoint:

- `POST /v1/search` ค้น RSS และ decode ทุกลิงก์ในครั้งเดียว
- `POST /v1/decode` decode Google News URL ที่มีอยู่แล้วแบบ single หรือ batch

> หมายเหตุ: ลิงก์ Google News รุ่นใหม่ต้องเรียก protocol `batchexecute` ที่ Google ไม่ได้ประกาศเป็น public API จึงอาจเปลี่ยนได้ในอนาคต และ Google อาจตอบ 429 เมื่อเรียกถี่เกินไป Service จึงมี delay, retry, จำกัด concurrency และ cache ใน memory ให้แล้ว

## รันตรง ๆ

```bash
cd google-news-resolver
API_KEY="change-this-secret" python server.py
```

Service จะฟังที่ `http://0.0.0.0:8080`

## รันด้วย Docker

```bash
docker build -t google-news-resolver .
docker run -d \
  --name google-news-resolver \
  --restart unless-stopped \
  --memory=2g \
  -p 8080:8080 \
  -e API_KEY="change-this-secret" \
  google-news-resolver
```

## เรียกจาก Agentflow: ค้นและ decode พร้อมกัน

```http
POST http://YOUR_SERVER:8080/v1/search
Authorization: Bearer change-this-secret
Content-Type: application/json
```

```json
{
  "query": "artificial intelligence",
  "country": "TH",
  "language": "th",
  "lookback_days": 3,
  "max_items": 20
}
```

ผลลัพธ์สำคัญ:

```json
{
  "status": "complete",
  "resolved_count": 2,
  "source_urls": [
    "https://publisher.example/article-1",
    "https://publisher.example/article-2"
  ],
  "items": [
    {
      "title": "ชื่อจาก RSS",
      "publisher": "Publisher",
      "published_at": "2026-08-28T08:00:00+00:00",
      "google_news_url": "https://news.google.com/rss/articles/...",
      "source_url": "https://publisher.example/article-1",
      "decode_method": "batchexecute"
    }
  ]
}
```

ใน Agentflow ให้ map `source_urls` เข้า Loop/Iterator แล้วส่งแต่ละค่าเข้า Web Scraping node หรือใช้ `items[*].source_url` หากต้องเก็บ title/publisher จาก RSS ด้วย

## Decode URL ที่มีอยู่แล้ว

Single URL:

```bash
curl -X POST http://127.0.0.1:8080/v1/decode \
  -H 'Authorization: Bearer change-this-secret' \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://news.google.com/rss/articles/ARTICLE_ID?oc=5"}'
```

Batch:

```json
{
  "urls": [
    "https://news.google.com/rss/articles/ARTICLE_ID_1?oc=5",
    "https://news.google.com/rss/articles/ARTICLE_ID_2?oc=5"
  ]
}
```

รับได้สูงสุด 50 URL ต่อ request และรักษาลำดับเดิมใน `items`

## Environment variables

| Variable | Default | หน้าที่ |
| --- | ---: | --- |
| `API_KEY` | ว่าง | ถ้ากำหนด จะบังคับ `Authorization: Bearer ...` |
| `HOST` | `0.0.0.0` | bind address |
| `PORT` | `8080` | HTTP port |
| `HTTP_TIMEOUT_SECONDS` | `15` | timeout ต่อ Google request |
| `DECODE_WORKERS` | `2` | จำนวน decode worker สูงสุด (จำกัดไว้ไม่เกิน 4) |
| `GOOGLE_REQUEST_DELAY_SECONDS` | `0.25` | ระยะห่างขั้นต่ำระหว่าง request ไป Google |
| `CACHE_TTL_SECONDS` | `21600` | cache URL เป็นวินาที (ค่าเริ่มต้น 6 ชั่วโมง) |
| `PROXY_URL` | ว่าง | HTTP/HTTPS proxy ของผู้ใช้เอง ถ้าจำเป็น |

## ทดสอบ

```bash
python -m unittest -v
python -m py_compile resolver.py server.py
```

## ข้อจำกัด

- Service นี้ resolve URL เท่านั้น ไม่ bypass Akamai, Cloudflare หรือ paywall ของเว็บปลายทาง
- ถ้าเว็บข่าวบล็อก Web Scraping node ให้ตัดข่าวนั้นออกหรือใช้ publisher อื่น
- อย่าเปิด endpoint สู่ public internet โดยไม่ตั้ง `API_KEY` และ reverse proxy HTTPS
- ถ้าเริ่มเจอ 429 อย่าเพิ่ม concurrency ให้ลด `DECODE_WORKERS` และเพิ่ม `GOOGLE_REQUEST_DELAY_SECONDS`

ดูที่มาของวิธี decode และ license notice ได้ใน `THIRD_PARTY_NOTICES.md`

## Web Scrape: `POST /v1/scrape`

ทุก setting ส่งมาใน body (มีค่า default ทุกตัว ยกเว้น `url`/`urls`)

```json
{
  "urls": ["https://example.com"],
  "max_depth": 1,
  "max_pages": 10,
  "same_domain": true,
  "include_patterns": ["/news/"],
  "exclude_patterns": ["\.pdf$"],
  "delay_seconds": 0.5,
  "timeout": 15,
  "max_chars": 20000,
  "include_links": false,
  "headers": {"Accept-Language": "th"}
}
```

| field | default | max |
|---|---|---|
| `max_depth` | 0 (เฉพาะหน้าที่ส่งมา) | 5 |
| `max_pages` | 10 | 200 |
| `timeout` (วินาที) | 15 | 60 |
| `max_chars` ต่อหน้า | 20000 | 200000 |
| `delay_seconds` | 0.5 | 10 |

Response แต่ละ item มี `url`, `final_url`, `depth`, `status`, `title`, `text`, `truncated` (และ `links` ถ้าเปิด `include_links`). บล็อก URL ที่ชี้ไป IP ภายใน/private (กัน SSRF) และดึงเฉพาะหน้า HTML
