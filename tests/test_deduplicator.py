from server.deduplicator import CrossTalkFilter, normalize_text, text_similarity


def frame(speaker, text, ts, rms, start=0.0):
    return {"type": "caption", "meeting_id": "m", "speaker": speaker, "text": text, "completed": True,
            "start": start, "end": start + 2.0, "ts": ts, "rms": rms}


def test_normalize_text():
    assert normalize_text("  Il Tracker, T12: ha PERSO!  ") == "il tracker t12 ha perso"


def test_similarity_handles_stt_noise():
    a = "il tracker T12 ha perso la comunicazione per due ore"
    b = "il tracker t 12 ha perso la comunicazione, per due ore."
    assert text_similarity(a, b) >= 0.9
    assert text_similarity("we should update the PR template", "I will export the VCOM data") < 0.5


def test_containment_counts_as_similar():
    full = "propongo di aggiungere un controllo automatico sui log SCADA ogni mattina"
    bleed = "aggiungere un controllo automatico sui log"
    assert text_similarity(full, bleed) == 1.0


def test_quieter_duplicate_suppressed_either_order():
    text = "ieri il tracker T12 ha perso la comunicazione per due ore"
    loud, quiet = frame("Muhammad", text, 1000.0, 0.08), frame("Gabriele", text + ".", 1000.9, 0.01)
    f = CrossTalkFilter()
    f.add(loud); f.add(quiet)
    assert f.should_emit(loud) is True and f.should_emit(quiet) is False
    g = CrossTalkFilter()
    g.add(quiet); g.add(loud)  # bleed arrives first
    assert g.should_emit(quiet) is False and g.should_emit(loud) is True


def test_equal_rms_keeps_first_arrival():
    text = "chiudiamo con le azioni e le scadenze di oggi"
    a, b = frame("A", text, 1000.0, 0.05), frame("B", text, 1000.5, 0.05)
    f = CrossTalkFilter()
    f.add(a); f.add(b)
    assert f.should_emit(a) is True and f.should_emit(b) is False


def test_outside_window_not_suppressed():
    text = "la versione tre della suite va distribuita a tutti i pc"
    f = CrossTalkFilter(window_s=2.0)
    f.add(frame("A", text, 1000.0, 0.08)); f.add(frame("B", text, 1005.0, 0.01))  # A ends at 1002: 3 s gap
    assert f.should_emit(frame("B", text, 1005.0, 0.01)) is True


def test_default_window_catches_same_room_echo_seconds_later():
    """Measured on a noisy 6-mic one-room run: the copy on the next speaker's mic lands 2.4-8 s later."""
    from server.settings import FIELDS
    text = "We also found a broken fence on the north side after the wind."
    true, echo = frame("John", text, 1000.0, 0.062), frame("Sara", text, 1005.7, 0.013)
    f = CrossTalkFilter(window_s=FIELDS["dedup_window_s"][1])
    f.add(true); f.add(echo)
    assert f.should_emit(true) is True and f.should_emit(echo) is False


def test_different_text_not_suppressed():
    f = CrossTalkFilter()
    a = frame("A", "the drop matches a grid event not a hardware fault", 1000.0, 0.08)
    b = frame("B", "per il report mensile servono i grafici degli angoli", 1000.3, 0.01)
    f.add(a); f.add(b)
    assert f.should_emit(b) is True


def test_short_phrases_never_suppressed():
    f = CrossTalkFilter()
    a, b = frame("A", "ok va bene", 1000.0, 0.08), frame("B", "ok, va bene", 1000.1, 0.01)
    f.add(a); f.add(b)
    assert f.should_emit(a) is True and f.should_emit(b) is True


def test_same_speaker_never_suppressed():
    text = "mi occupo io della parte autocad entro la prossima settimana"
    f = CrossTalkFilter()
    f.add(frame("A", text, 1000.0, 0.08, start=0.0)); f.add(frame("A", text, 1000.5, 0.01, start=2.0))
    assert f.should_emit(frame("A", text, 1000.5, 0.01, start=2.0)) is True


def test_prune_forgets_old_frames():
    text = "gabriele puoi verificare i dati dell inverter entro venerdi"
    f = CrossTalkFilter(keep_s=20.0)
    f.add(frame("A", text, 1000.0, 0.08))
    f.prune(now=1000.0 + 25)
    assert f.should_emit(frame("B", text, 1000.5, 0.01)) is True


def test_room_noise_filter_matches_measured_behaviour():
    from server.deduplicator import is_room_noise
    assert is_room_noise("Thank you.", 0.0005, 0.005)           # silence
    assert is_room_noise("감사합니다.", 0.012, 0.005)            # stock phantom, quiet
    assert is_room_noise("Grazie a tutti.", 0.035, 0.005)       # Italian Whisper phantom
    assert is_room_noise("Oh okay", 0.015, 0.005)                 # 2 words, quiet
    assert not is_room_noise("Thank you.", 0.07, 0.005)           # said out loud: kept
    assert not is_room_noise("ok", 0.05, 0.005)                   # short but at speech volume: kept
    assert not is_room_noise("il tracker ha perso la comunicazione", 0.012, 0.005)  # real sentence, quiet mic
    assert not is_room_noise("Thank you.", 0.0, 0)                # filter off


def test_merge_internal_and_remote_drops_echo_and_numbers_remote():
    from server.deduplicator import merge_internal_and_remote
    rows = [
        {"speaker": "Muhammad Abbasi", "text": "Controlliamo i pannelli del settore B.", "start": 0.0, "end": 3.0, "ts": 100.0},
        {"speaker": "Remote-Call", "text": "controlliamo i pannelli del settore b", "start": 0.2, "end": 3.2, "ts": 100.5},
        {"speaker": "Remote-Call", "text": "Va bene, quando arrivano i tecnici?", "start": 5.0, "end": 8.0, "ts": 105.0},
        {"speaker": "Remote-Call", "text": "Possiamo mercoledì mattina alle otto.", "start": 15.0, "end": 18.0, "ts": 115.0},
    ]
    merged = merge_internal_and_remote(rows)
    assert [r["speaker"] for r in merged] == ["Muhammad Abbasi", "Remote-1", "Remote-2"]


def test_copy_inside_a_long_sentence_is_caught_even_if_it_starts_late():
    """Live run sim-room6-v7: John's 9 s sentence started at 47.7 s; Sara's mic transcribed only its tail
    from 52.9 s (8.2 s later, past the window) but it ended at the same moment. Spans overlap: a copy."""
    from server.settings import FIELDS
    true = frame("John", "We also found a broken fence on the north side after the wind.", 1000.0, 0.0357, start=47.69)
    true["end"] = 56.69
    echo = frame("Sara", "We also found a broken fence on the north side after the end.", 1008.18, 0.0127, start=52.85)
    echo["end"] = 56.73
    f = CrossTalkFilter(window_s=FIELDS["dedup_window_s"][1])
    f.add(true); f.add(echo)
    assert f.should_emit(true) is True and f.should_emit(echo) is False


def test_same_words_said_again_well_after_the_first_sentence_ended_are_kept():
    text = "Let us move on to the next point on the agenda."
    first, later = frame("John", text, 1000.0, 0.05), frame("Sara", text, 1011.0, 0.01)  # first ends at 1002
    f = CrossTalkFilter(window_s=8.0)
    f.add(first); f.add(later)
    assert f.should_emit(later) is True


def test_drop_cross_talk_keeps_the_louder_copy_in_a_batch_transcript():
    """The minutes' batch transcript has one track per mic; a voice heard on a neighbour's mic is a
    quieter copy at the same time and must not be credited twice."""
    from server.deduplicator import drop_cross_talk
    rows = [
        {"speaker": "John", "text": "I can fix the fence on Monday if the materials arrive", "start": 10.0, "end": 13.0, "ts": 1010.0, "rms": 0.05},
        {"speaker": "Sara", "text": "I can fix the fence on Monday if the materials arrive", "start": 10.2, "end": 13.1, "ts": 1010.2, "rms": 0.01},
        {"speaker": "Sara", "text": "Mancano ancora le firme del tecnico per due rapporti", "start": 20.0, "end": 23.0, "ts": 1020.0, "rms": 0.05},
    ]
    assert [(r["speaker"], r["start"]) for r in drop_cross_talk(rows)] == [("John", 10.0), ("Sara", 20.0)]
