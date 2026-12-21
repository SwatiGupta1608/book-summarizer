from app.services.documents import chunk_pages, word_count


def test_word_count_matches_frontend_rule():
    assert word_count("  one two\nthree\t four ") == 4


def test_chunks_cover_text_with_overlap_and_pages():
    pages = [" ".join(f"p{n}w{i}" for i in range(300)) for n in range(1, 5)]  # 4 pages x 300 words
    chunks = chunk_pages(pages, size=500, overlap=60)
    assert [c.idx for c in chunks] == list(range(len(chunks)))
    assert chunks[0].page_start == 1 and chunks[0].page_end == 2
    assert chunks[-1].page_end == 4
    # neighbours share exactly `overlap` words
    assert chunks[0].text.split()[-60:] == chunks[1].text.split()[:60]
    # every word appears in at least one chunk
    covered = set(w for c in chunks for w in c.text.split())
    assert covered == set(w for p in pages for w in p.split())


def test_short_text_single_chunk():
    chunks = chunk_pages(["just a few words here"])
    assert len(chunks) == 1 and chunks[0].page_start == chunks[0].page_end == 1
