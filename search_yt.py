import asyncio
import gzip
import urllib.request
import zlib
from html.parser import HTMLParser
from urllib.parse import quote_plus

# YouTube's pages carry a 13 KB response header since Dec 2026, past the 8 KB
# aiohttp 3.8 accepts ("Header value is too long"), so they are fetched with
# urllib, which has no such limit. Same headers aiohttp sent.
_HEADERS = {"User-Agent": "Python/3.11 aiohttp/3.8.6", "Accept-Encoding": "gzip, deflate"}
TIMEOUT = 15


def _get(url):
  req = urllib.request.Request(url, headers=_HEADERS)
  with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
    body = resp.read()
    encoding = resp.headers.get("Content-Encoding", "")
    if encoding == "gzip":
      body = gzip.decompress(body)
    elif encoding == "deflate":
      body = zlib.decompress(body)
    charset = resp.headers.get_content_charset() or "utf-8"
  return body.decode(charset, "replace")


async def _fetch(url):
  return await asyncio.to_thread(_get, url)


class TitleParser(HTMLParser):
  def __init__(self):
    HTMLParser.__init__(self)
    self.recording = 0
    self.title = ''

  def handle_starttag(self, tag, attributes):
    if tag == 'title':
      self.recording = 1

  def handle_endtag(self, tag):
    if tag == 'title' and self.recording:
      self.recording -= 1

  def handle_data(self, data):
    if self.recording:
     self.title = data[:-10]

class LinkParser(HTMLParser):
  def __init__(self):
    HTMLParser.__init__(self)
    self.link = ''

  def handle_data(self, data):
    if data.find('watch?v=') != -1:
      self.link = data[data.find('watch?v='):data.find('watch?v=') + 19]


async def search(query: str):
  """
  Takes a query and returns a title and link of the first YouTube search response
  :params: query - str
  """

  #Fetch the HTML of the search page
  # ' Audio' biases the results towards audio uploads, but for some phrases
  # youtube answers with a page holding no video results at all, so fall back
  # to the bare query rather than reporting the song as missing.
  for term in (query + ' Audio', query):
    url = f"https://www.youtube.com/results?search_query={quote_plus(term)}"
    html = await _fetch(url)

    #Parse it for the first suggestion link
    parser = LinkParser()
    parser.feed(html)
    if parser.link:
      break
  else:
    raise LookupError(query)

  link = f"https://www.youtube.com/{parser.link}"

  #Parse the suggestion link for the title
  video_html = await _fetch(link)
  parser = TitleParser()
  parser.feed(video_html)
  title = parser.title

  return[title, link]


if __name__ == "__main__":
    # pass
    # Test
    while True:
        query = input("Type video name: ")
        print(search(query))
    
