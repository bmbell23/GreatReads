"""#469: word credit follows the text position, not the layout-dependent page fraction."""
import pytest

from greatreads import ereader_api

W = 166


@pytest.fixture()
def flush(client, tmp_path, monkeypatch):
    monkeypatch.setattr(ereader_api, 'GREATREADS_DB', str(tmp_path / 'gr.db'))
    monkeypatch.setattr(ereader_api, 'PROGRESS_FILE', str(tmp_path / 'progress.json'))

    def _flush(progress, text=None, **extra):
        body = {'format': 'epub', 'progress': progress, 'activityMs': 40000, 'activityWords': W,
                'clientDate': '2026-12-28', 'sessionId': 's', 'sessionStart': 1, **extra}
        if text is not None:
            body['textFrac'] = text
        before = _words()
        r = client.put('/api/progress/660', json=body)
        assert r.status_code == 200
        return _words() - before, r.json()

    def _words():
        conn = ereader_api._gr_db()
        try:
            ereader_api._ensure_reading_sessions_table(conn)
            return conn.execute('SELECT COALESCE(SUM(words),0) FROM reading_sessions').fetchone()[0]
        finally:
            conn.close()

    _flush.client = client
    return _flush


def test_switch_to_scroll_credits_the_first_new_page(flush):
    flush(482 / 907, .5300)                             # Pages
    assert flush(475 / 895, .5311)[0] == W              # Scroll: lower fraction, further on


def test_rereading_earns_time_only(flush):
    flush(.50, .50)
    flush(.52, .52)
    assert flush(.51, .51)[0] == 0
    assert flush(.525, .515)[0] == 0                    # higher fraction, but old text
    assert flush(.53, .53)[0] == W


def test_without_text_position_uses_progress(flush):
    flush(.50)
    assert flush(.49)[0] == 0
    assert flush(.51)[0] == W


def test_first_text_position_behind_the_old_mark_stays_behind(flush):
    flush(.60)
    words, item = flush(.50, .48)
    assert words == 0 and item['maxText'] == pytest.approx(.58)
    assert flush(.55, .53)[0] == 0
    assert flush(.61, .59)[0] == W


def test_audio_moving_ahead_moves_the_mark(flush):
    flush(.50, .48)
    _, item = flush(.60, mediaType='audiobook')
    assert 'maxText' not in item
    assert flush(.55, .53)[0] == 0
    # An older reader that is not ahead leaves the mark alone.
    assert flush(.54)[1]['maxText'] == pytest.approx(.58)


def test_credit_from_here_resets_both_marks(flush):
    flush(.60, .58)
    flush(.50, .48)
    flush.client.post('/api/progress/660/reset-credit-mark')
    assert flush(.505, .485)[0] == W


@pytest.mark.parametrize('bad', [True, -1, 2, 'x'])
def test_bad_text_position_is_ignored(flush, bad):
    assert 'textFrac' not in flush(.5, bad)[1]
