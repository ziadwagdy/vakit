"""Verify fade timing and cancellation without playing sound."""
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from ezan.audio import Player


class FadeInTests(unittest.TestCase):
    def setUp(self):
        import gi
        gi.require_version('Gst', '1.0')
        from gi.repository import Gst
        self.pipeline = Mock()
        self.pipeline.set_state.return_value = Gst.StateChangeReturn.ASYNC
        self.gain = Mock()
        self.sink = Mock()
        elements = {'playbin': self.pipeline, 'volume': self.gain, 'pulsesink': self.sink}
        with patch.object(Gst.ElementFactory, 'make', side_effect=lambda kind, _: elements[kind]):
            self.player = Player()
        self.output = patch('ezan.audio.output_target', return_value=(None, 'test'))
        self.output_target = self.output.start()
        self.addCleanup(self.output.stop)
        self.timer = patch.object(self.player.GLib, 'timeout_add', return_value=123)
        self.timer.start()
        self.addCleanup(self.timer.stop)
        self.remove = patch.object(self.player.GLib, 'source_remove')
        self.remove_source = self.remove.start()
        self.addCleanup(self.remove.stop)
        self.path = patch('ezan.audio.sound_path', return_value=Mock(
            is_file=Mock(return_value=True), resolve=Mock(return_value=Path('/tmp/ezan.mp3'))))
        self.path.start()
        self.addCleanup(self.path.stop)
        self.system = patch('ezan.audio.system_volume', return_value=1.0)
        self.system_volume = self.system.start()
        self.addCleanup(self.system.stop)

    def assertVolume(self, heard):
        name, value = self.gain.set_property.call_args[0]
        self.assertEqual(name, 'volume')
        self.assertAlmostEqual(value, heard ** 3)
        # The stream stays fixed so a volume restored by the system cannot cause a burst.
        self.pipeline.set_property.assert_called_with('volume', 1.0)

    def position(self, seconds):
        self.pipeline.query_position.return_value = (True, seconds * self.player.Gst.SECOND)
        return self.player._fade_in()

    def test_fades_from_low_start_to_selected_volume_using_playback_time(self):
        self.player.play('ogle', .75)
        self.assertVolume(.15)
        self.pipeline.query_position.return_value = (False, -1)
        self.assertTrue(self.player._fade_in())
        self.assertVolume(.15)
        for seconds, heard in [(0, .15), (2.5, .3), (5, .45), (10, .75)]:
            self.assertEqual(self.position(seconds), seconds < 10)
            self.assertVolume(heard)
        self.assertIsNone(self.player._fade_source)

    def test_start_is_equally_quiet_whatever_the_system_volume(self):
        for system in [1.0, .5, .3]:
            self.system_volume.return_value = system
            self.player.play('ogle', .75)
            self.assertVolume(.15 / system)
            self.position(10)
            self.assertVolume(min(1.0, .75 / system))

    def test_unknown_system_volume_falls_back_to_selected_scale(self):
        self.system_volume.return_value = None
        self.player.play('ogle', .75)
        self.assertVolume(.15)

    def test_volume_changes_preserve_fade_and_mute(self):
        self.player.play('ogle', .75)
        self.position(5)
        self.player.set_volume(.55)
        self.assertVolume(.35)
        self.player.set_volume(0)
        self.position(8)
        self.assertVolume(0)

    def test_stop_cancels_timer_and_replay_starts_quietly(self):
        self.player.play('ogle', .8)
        self.position(5)
        self.player.stop()
        self.remove_source.assert_called_once_with(123)
        self.assertIsNone(self.player._fade_source)
        self.pipeline.set_state.assert_called_with(self.player.Gst.State.NULL)
        self.player.play('ogle', .8)
        self.assertVolume(.15)

    def test_playback_failure_does_not_leave_a_timer(self):
        self.pipeline.set_state.return_value = self.player.Gst.StateChangeReturn.FAILURE
        with self.assertRaises(RuntimeError):
            self.player.play('ogle', .8)
        self.assertIsNone(self.player._fade_source)

    def test_plays_to_chosen_output_and_reads_its_volume(self):
        self.output_target.return_value = (('hdmi', 56), 'test')
        self.player.play('ogle', .8)
        self.sink.set_property.assert_called_with('device', 'hdmi')
        self.system_volume.assert_called_with(('hdmi', 56))
        self.output_target.return_value = (None, 'test')
        self.player.play('ogle', .8)
        self.sink.set_property.assert_called_with('device', None)


def dump(configured, *sinks):
    meta = {'type': 'PipeWire:Interface:Metadata', 'props': {'metadata.name': 'default'},
            'metadata': [{'key': 'default.audio.sink', 'value': {'name': 'speakers'}}]}
    if configured:
        meta['metadata'].append({'key': 'default.configured.audio.sink', 'value': {'name': configured}})
    nodes = [{'type': 'PipeWire:Interface:Node', 'id': 40 + i,
              'info': {'props': {'media.class': 'Audio/Sink', 'node.name': name}}}
             for i, name in enumerate(sinks)]
    return [meta] + nodes


class OutputChoiceTests(unittest.TestCase):
    HDMI = 'alsa_output.pci-0000_00_03.0.hdmi-stereo'
    SPEAKERS = 'alsa_output.pci-0000_00_1b.0.analog-stereo'

    def choose(self, *args):
        from ezan.audio import choose_output
        return choose_output(dump(*args))[0]

    def test_uses_configured_output_even_when_current_default_fell_back(self):
        self.assertEqual(self.choose(self.HDMI, self.SPEAKERS, self.HDMI), (self.HDMI, 41))

    def test_follows_hdmi_card_recreated_under_a_new_instance_name(self):
        renamed = 'alsa_output.pci-0000_00_03.0.11.hdmi-stereo'
        self.assertEqual(self.choose(self.HDMI, self.SPEAKERS, renamed), (renamed, 41))

    def test_does_not_confuse_different_devices_or_profiles(self):
        self.assertIsNone(self.choose(self.HDMI, self.SPEAKERS, 'alsa_output.pci-0000_00_03.0.hdmi-surround'))
        self.assertIsNone(self.choose('bluez_output.70_8C.1', self.SPEAKERS))

    def test_missing_output_or_setting_falls_back_to_system_default(self):
        self.assertIsNone(self.choose(self.HDMI, self.SPEAKERS))
        self.assertIsNone(self.choose(None, self.SPEAKERS, self.HDMI))

    def test_accepts_metadata_value_as_json_text(self):
        from ezan.audio import choose_output
        data = dump(None, self.HDMI)
        data[0]['metadata'].append({'key': 'default.configured.audio.sink',
                                    'value': '{"name": "%s"}' % self.HDMI})
        self.assertEqual(choose_output(data)[0], (self.HDMI, 40))


if __name__ == '__main__':
    unittest.main()
