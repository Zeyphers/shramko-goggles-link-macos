"""Tests for macos-native/validate.py (stream validator from PR #11 by jonkers71).

Pure Python, no Mac and no ffmpeg: FFmpeg trace_headers lines are built here as text.
Run: python -X utf8 -m pytest tests/test_validate_stream.py   (or python -X utf8 tests/test_validate_stream.py)
"""
import contextlib
import io
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'macos-native'))

import validate  # noqa: E402


def field(name, value, width):
    return f'[trace_headers @ 0x1] 0          {name:<40} {value:0{width}b} = {value}'


def nal(kind, ref=3):
    return [field('nal_ref_idc', ref, 2), field('nal_unit_type', kind, 5)]


def stream(pictures, frame_bits=4, poc_bits=5, aud=True, poc_step=1, refs=None, gop=None):
    """Trace of `pictures` access units, IDR at 0 (and every `gop`), P slices after it."""
    lines = []
    since = ref_count = 0
    for i in range(pictures):
        idr = i == 0 or (gop and i % gop == 0)
        if idr:
            since = ref_count = 0
        if aud:
            lines += nal(9, 0)
        if idr:
            lines += nal(7) + [field('seq_parameter_set_id', 0, 1),
                               field('log2_max_frame_num_minus4', frame_bits - 4, 3),
                               field('max_num_ref_frames', 1, 3),
                               field('frame_mbs_only_flag', 1, 1)]
            lines += nal(8) + [field('pic_parameter_set_id', 0, 1), field('seq_parameter_set_id', 0, 1),
                               field('num_ref_idx_l0_default_active_minus1', 0, 1)]
        ref = 3 if refs is None or refs[i] else 0
        lines += nal(5 if idr else 1, ref)
        lines += [field('first_mb_in_slice', 0, 1), field('slice_type', 7 if idr else 5, 4),
                  field('pic_parameter_set_id', 0, 1),
                  field('frame_num', ref_count % (1 << frame_bits), frame_bits),
                  field('pic_order_cnt_lsb', (since * poc_step) % (1 << poc_bits), poc_bits)]
        if ref:
            ref_count += 1
        since += 1
    return lines


def run(check, lines, frames):
    with contextlib.redirect_stdout(io.StringIO()):
        check(lines, frames)


class DefaultPath(unittest.TestCase):
    """The stream as VideoToolbox emits it, with no SPS/slice rewrite (the default path)."""

    def test_unrewritten_stream_passes(self):
        # 8-bit frame_num, no AUDs, POC step 2 that wraps inside the IDR period.
        lines = stream(300, frame_bits=8, poc_bits=8, aud=False, poc_step=2, gop=200)
        run(validate.validate_trace_default, lines, 300)

    def test_non_reference_pictures_do_not_advance_frame_num(self):
        refs = [i % 2 == 0 for i in range(20)]
        run(validate.validate_trace_default, stream(20, frame_bits=6, refs=refs), 20)

    def test_missing_idr_parameter_sets_fail(self):
        lines = [line for line in stream(5, aud=False) if 'nal_unit_type' not in line or '= 8' not in line]
        with self.assertRaises(SystemExit):
            run(validate.validate_trace_default, lines, 5)

    def test_wrong_frame_num_fails(self):
        lines = stream(5, frame_bits=5)
        bad = field('frame_num', 1, 5)
        lines[[i for i, line in enumerate(lines) if 'frame_num ' in line][2]] = bad
        with self.assertRaises(SystemExit):
            run(validate.validate_trace_default, lines, 5)

    def test_stuck_poc_fails(self):
        with self.assertRaises(SystemExit):
            run(validate.validate_trace_default, stream(5, poc_step=0), 5)

    def test_frame_count_mismatch_fails(self):
        with self.assertRaises(SystemExit):
            run(validate.validate_trace_default, stream(5), 6)


class RewrittenPath(unittest.TestCase):
    """The author's strict check stays as he wrote it, behind --rewritten."""

    def test_rewritten_stream_passes(self):
        run(validate.validate_trace, stream(40, frame_bits=4, poc_bits=5), 40)

    def test_strict_check_rejects_unrewritten_stream(self):
        with self.assertRaises(SystemExit):
            run(validate.validate_trace, stream(40, frame_bits=8, aud=False), 40)


class AdjacentIdr(unittest.TestCase):
    """Two IDR pictures in a row fail on both trace paths unless allow_adjacent_idr (PR #82)."""
    def test_default_path_refuses_two_idrs(self):
        with self.assertRaisesRegex(SystemExit, r'pictures 0 and 1'):
            run(validate.validate_trace_default, stream(4, frame_bits=8, aud=False, gop=1), 4)

    def test_rewritten_path_refuses_two_idrs(self):
        with self.assertRaisesRegex(SystemExit, r'pictures 0 and 1'):
            run(validate.validate_trace, stream(4, gop=1), 4)

    def test_flag_allows_two_idrs(self):
        with contextlib.redirect_stdout(io.StringIO()):
            validate.validate_trace_default(stream(4, frame_bits=8, aud=False, gop=1), 4, True)
            validate.validate_trace(stream(4, gop=1), 4, True)


START = b'\0\0\0\1'
AUD = START + b'\x09\xf0'
KEY_AU = AUD + START + b'\x67\x42' + START + b'\x68\xce' + START + b'\x65\x88'
P_AU = AUD + START + b'\x41\x9a'


def sglf(au, flags, t_us=0, magic=b'SGLF'):
    return validate.SGLF.pack(magic, len(au), flags, t_us) + au


def check(data, allow=False):
    with contextlib.redirect_stdout(io.StringIO()):
        records = validate.read_sglf(data)
        validate.check_sglf(records, allow)
        validate.report_sglf_times(records)
    return records


class SglfRecords(unittest.TestCase):
    """--sglf: the record layout of macos-native/sgl-capture, checked before FFmpeg (PR #82)."""
    def test_layout_matches_the_sender(self):
        import struct
        self.assertEqual(validate.SGLF.format, '<4sIBQ')
        self.assertEqual(validate.SGLF.size, struct.calcsize('<4sIBQ'))

    def test_good_records_pass(self):
        data = sglf(KEY_AU, 1, 1000) + sglf(P_AU, 0, 11000) + sglf(P_AU, 0, 21000)
        records = check(data)
        self.assertEqual([r[1] for r in records], [1, 0, 0])
        self.assertEqual(records[1][3], P_AU)

    def test_broken_records_fail_with_offset(self):
        good = sglf(KEY_AU, 1)
        cases = {
            'bad magic': good + sglf(P_AU, 0, magic=b'SGLX'),
            'truncated header': good + sglf(P_AU, 0)[:10],
            'truncated access unit': good + sglf(P_AU, 0)[:-1],
            'unknown flag bits': good + sglf(P_AU, 2),
            'keyframe flag is not set': good + sglf(KEY_AU, 0),
            'no IDR slice': good + sglf(P_AU, 1),
            'two keyframes in a row': good + sglf(KEY_AU, 1),
        }
        for message, data in cases.items():
            with self.subTest(message), self.assertRaisesRegex(SystemExit, f'record 1 at byte {len(good)}.*{message}'):
                check(data)

    def test_access_unit_layout_fails(self):
        for au in (P_AU[len(AUD):],                    # no AUD first
                   AUD + P_AU,                         # two AUDs
                   AUD,                                # no slice
                   AUD + START + b'\x65\x88'):         # keyframe without SPS and PPS
            with self.subTest(au=au), self.assertRaises(SystemExit):
                check(sglf(au, 1 if b'\x65' in au else 0))

    def test_length_limits(self):
        with self.assertRaisesRegex(SystemExit, 'length 0'):
            check(validate.SGLF.pack(b'SGLF', 0, 0, 0))
        with self.assertRaisesRegex(SystemExit, 'outside'):
            check(validate.SGLF.pack(b'SGLF', validate.SGLF_MAX + 1, 0, 0))

    def test_adjacent_keyframes_allowed_with_flag(self):
        self.assertEqual(len(check(sglf(KEY_AU, 1) + sglf(KEY_AU, 1), allow=True)), 2)

    def test_empty_nal_and_misplaced_parameter_sets_fail(self):
        prefix = sglf(KEY_AU, 1) + sglf(P_AU, 0)
        _, aud, sps, pps, idr = KEY_AU.split(START)
        misplaced = START + START.join((aud, idr, sps, pps))
        for message, record in (
            ('empty NAL unit', sglf(P_AU + START, 0)),
            ('keyframe must start with AUD, SPS, PPS', sglf(misplaced, 1)),
        ):
            with self.subTest(message), self.assertRaisesRegex(SystemExit, f'record 2 at byte {len(prefix)}.*{message}'):
                check(prefix + record)


class SglfCommandLine(unittest.TestCase):
    """Exercise --sglf through argument parsing, with the downstream checks stubbed."""

    def run_sglf(self, data, frames):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'input.sglf'
            path.write_bytes(data)
            with patch.object(sys, 'argv', ['validate.py', str(path), str(frames), '--sglf']):
                validate.main()

    def test_record_count_mismatch_stops_before_stream_validation(self):
        data = sglf(KEY_AU, 1) + sglf(P_AU, 0)
        for expected in (1, 3):
            with (
                self.subTest(expected=expected),
                contextlib.redirect_stdout(io.StringIO()),
                patch.object(validate, 'validate_stream') as downstream,
            ):
                with self.assertRaisesRegex(SystemExit, f'2 SGLF records, expected {expected}'):
                    self.run_sglf(data, expected)
                downstream.assert_not_called()

    def test_equal_and_backward_times_reach_stream_validation(self):
        data = sglf(KEY_AU, 1, 1000) + sglf(P_AU, 0, 11000) + sglf(KEY_AU, 1, 11000) + sglf(P_AU, 0, 6000)
        output = io.StringIO()

        def check_unwrapped_stream(args, stream):
            self.assertEqual(Path(stream).read_bytes(), (KEY_AU + P_AU) * 2)

        with (
            contextlib.redirect_stdout(output),
            patch.object(validate, 'validate_stream', side_effect=check_unwrapped_stream) as downstream,
        ):
            self.run_sglf(data, 4)
        downstream.assert_called_once()
        self.assertIn('1 equal and 1 backward steps', output.getvalue())
        self.assertIn('first backward step at record 3', output.getvalue())


if __name__ == '__main__':
    unittest.main()
