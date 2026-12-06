"""What a saved link turned out to be. Stored as sources.meta.kind by the fetch stage.

video     the default (also when the key is absent): audio, frames, transcript
photos    a photo carousel: the pictures take the frames' place, there is no audio
article   a readable web page: its text takes the transcript's place, a lead image is the frame
thread    a discussion thread (Reddit): the post and its best comments are stored as transcript
          segments like an article's paragraphs; pictures of the post are the frames
bookmark  nothing could be read: the source keeps the link, a title if the page gave one, and
          the owner's note. It is a finished source, not a failure.
"""

VIDEO = "video"
PHOTOS = "photos"
ARTICLE = "article"
THREAD = "thread"
BOOKMARK = "bookmark"
KINDS = (VIDEO, PHOTOS, ARTICLE, THREAD, BOOKMARK)
TEXT_KINDS = (ARTICLE, THREAD)  # the text takes the transcript's place (plain lines, no times)


def source_kind(source: dict | None) -> str:
    kind = ((source or {}).get("meta") or {}).get("kind")
    return kind if kind in KINDS else VIDEO


def is_video(source: dict | None) -> bool:
    return source_kind(source) == VIDEO
