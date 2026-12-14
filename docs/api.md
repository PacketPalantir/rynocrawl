# API

rynocrawl's API is compatible with the part of Firecrawl's v2 API that agents
use to read the web. Request and response fields were tested against
self-hosted Firecrawl 2.11.900 and `firecrawl-py` 4.17.0. The
[README](../README.md#api) lists the endpoints.

## Example

A scrape request:

```bash
curl -s http://127.0.0.1:3002/v2/scrape \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com", "formats": ["markdown"]}'
```

The full response:

```json
{
  "success": true,
  "data": {
    "markdown": "This domain is for use in documentation examples without needing permission. ...",
    "metadata": {
      "viewport": "width=device-width,initial-scale=1",
      "title": "Example Domain",
      "language": "en",
      "favicon": "data:,",
      "url": "https://example.com/",
      "sourceURL": "https://example.com",
      "statusCode": 200,
      "contentType": "text/html; charset=utf-8"
    }
  }
}
```

## Differences from Firecrawl

- Crawls are small and synchronous. The response contains every page, up to
  10 by default (`CRAWL_MAX_PAGES`). There is no job to poll, and
  `GET /v2/crawl/<id>` returns a 404 that explains this.
- Search returns each result's title, URL and description without loading the
  pages. Scrape any result you want to read.
- Map reads the site's sitemaps. If the site has none, it returns the links on
  the site's start page.
- By default, rynocrawl keeps only the page's `main` element or its single
  `article`. Menus, sidebars, small forms and cookie banners are dropped. Send
  `"onlyMainContent": false` to get the whole page. Hidden text is always
  removed.
- The following Firecrawl features are not implemented. Requesting one returns
  an error that names the alternative.
  - the cloud-only extract, agent, research and monitor endpoints
  - page `actions` (use a [browser session](browser-sessions.md))
  - `scrapeOptions` on search
  - the `screenshot`, `summary`, `json` and `changeTracking` formats
