"""Use the five recordings distributed by Diyanet, without redistributing the APK."""
import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import zipfile

from .core import APK_URL, PRAYERS, data_dir, get_bytes, write_bytes, write_json

# Reviewed upstream artifact downloaded over verified HTTPS on 2026-10-24.
# An upstream change requires an explicit source review and pin update.
OFFICIAL_APK_SHA256 = '056208524ac758ab50b98e7cd4ae6828fdef04a70780100a03591b8485e96afa'
FADE_IN_SECONDS = 10
# Ezan always begins at this loudness as heard through the speakers, whatever the
# system volume is, then rises to the selected volume. Levels use the same cubic
# scale as Ubuntu's volume slider, so 0.15 sounds like the system slider at 15%.
FADE_START_LEVEL = 0.15


def system_volume(target=None):
    """Output volume on Ubuntu's slider scale (0..1+), or None if unknown.

    target is the (name, id) from output_target(); without one, the current default."""
    wp_node = str(target[1]) if target else '@DEFAULT_AUDIO_SINK@'
    pa_sink = target[0] if target else '@DEFAULT_SINK@'
    commands = [(['wpctl', 'get-volume', wp_node], r'Volume:\s*([0-9.]+)', 1),
                (['pactl', 'get-sink-volume', pa_sink], r'(\d+)%', 100)]
    for command, pattern, scale in commands:
        if not shutil.which(command[0]):
            continue
        try:
            out = subprocess.run(command, capture_output=True, text=True, timeout=1, check=True).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        match = re.search(pattern, out)
        if match:
            return float(match.group(1)) / scale
    return None


def _device_key(node_name):
    # PipeWire may re-create a card after an HDMI hotplug and add an instance number:
    # alsa_output.pci-0000_00_03.0.hdmi-stereo -> alsa_output.pci-0000_00_03.0.3.hdmi-stereo
    match = re.fullmatch(r'(.*?\.\d+)(?:\.\d+)?\.([^.]+)', node_name)
    return (match.group(1), match.group(2)) if match else (node_name, None)


def choose_output(dump):
    """Pick the sink chosen in Ubuntu's Sound settings from a pw-dump list.

    PipeWire's *current* default falls back to the highest-priority sink (usually the
    laptop speakers) whenever the chosen output blinks out, as HDMI does on a
    hotplug re-detection, and a stream opened in that moment stays there. The
    *configured* default keeps the user's choice, so ezan goes there directly.
    Returns ((name, id) or None, description for the log)."""
    configured, sinks = None, {}
    for obj in dump:
        kind = obj.get('type', '').rsplit(':', 1)[-1]
        if kind == 'Metadata' and (obj.get('props') or {}).get('metadata.name') == 'default':
            for entry in obj.get('metadata') or []:
                if entry.get('key') == 'default.configured.audio.sink':
                    value = entry.get('value')
                    if isinstance(value, str):
                        try:
                            value = json.loads(value)
                        except ValueError:
                            value = None
                    if isinstance(value, dict) and isinstance(value.get('name'), str):
                        configured = value['name']
        elif kind == 'Node':
            props = (obj.get('info') or {}).get('props') or {}
            if props.get('media.class') == 'Audio/Sink' and isinstance(props.get('node.name'), str):
                sinks[props['node.name']] = obj.get('id')
    seen = 'chosen=%s available=%s' % (configured, sorted(sinks))
    if not configured:
        return None, seen
    if configured in sinks:
        return (configured, sinks[configured]), seen
    key = _device_key(configured)
    for name in sorted(sinks):
        if key[1] and _device_key(name) == key:
            return (name, sinks[name]), seen
    return None, seen


def output_target():
    """(name, id) of the sink chosen in Ubuntu's Sound settings, or None to use the default."""
    if not shutil.which('pw-dump'):
        return None, 'pw-dump not found'
    try:
        out = subprocess.run(['pw-dump'], capture_output=True, text=True, timeout=3, check=True).stdout
        return choose_output(json.loads(out))
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        return None, 'pw-dump failed: %s' % e


def sound_path(prayer):
    if prayer not in PRAYERS:
        raise ValueError('Unknown prayer')
    return data_dir() / 'sounds' / f'ezan_{prayer}.mp3'


def sounds_ready():
    return all(sound_path(p).is_file() and sound_path(p).stat().st_size > 1000 for p in PRAYERS)


def install_sounds(apk_bytes=None):
    data = apk_bytes if apk_bytes is not None else get_bytes(APK_URL, limit=80_000_000)
    if hashlib.sha256(data).hexdigest() != OFFICIAL_APK_SHA256:
        raise ValueError('The Diyanet download differs from the reviewed APK. No audio was installed. '
                         'Check for a Vakit update; do not bypass the checksum.')
    # Extract only exact known media paths; no APK code is executed or installed.
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        payloads = {}
        for p in PRAYERS:
            name = f'assets/sounds/ezan_{p}.mp3'
            if sum(i.filename == name for i in z.infolist()) != 1:
                raise ValueError('Duplicate or missing recording in official source.')
            info = z.getinfo(name)
            if not 1000 < info.file_size < 20_000_000:
                raise ValueError('Unexpected recording size in official source.')
            payloads[p] = z.read(name)
    hashes = {}
    for p, payload in payloads.items():
        path = sound_path(p)
        write_bytes(path, payload)
        hashes[p] = hashlib.sha256(payload).hexdigest()
    write_json(data_dir() / 'sounds/source.json', dict(source=APK_URL, apk_sha256=hashlib.sha256(data).hexdigest(),
                                                      recordings_sha256=hashes))


class Player:
    def __init__(self, on_error=None, on_end=None):
        import gi
        gi.require_version('Gst', '1.0')
        from gi.repository import GLib, Gst
        self.GLib, self.Gst = GLib, Gst
        self._fade_source = None
        self._fade_progress = 1.0
        self._target_volume = 0.0
        self._system_volume = 1.0
        Gst.init(None)
        self.playbin = Gst.ElementFactory.make('playbin', 'ezan-player')
        if not self.playbin:
            raise RuntimeError('GStreamer playbin is missing. Install gstreamer1.0-plugins-base.')
        self.on_error, self.on_end = on_error, on_end
        # The fade is applied to the audio itself. PipeWire restores the previous stream
        # volume when a new stream opens, which would let a loud burst through first.
        self.gain = Gst.ElementFactory.make('volume', 'ezan-gain')
        if not self.gain:
            raise RuntimeError('GStreamer volume filter is missing. Install gstreamer1.0-plugins-base.')
        self.playbin.set_property('audio-filter', self.gain)
        # An explicit PulseAudio/PipeWire sink lets each ezan be sent to a named output.
        # Without it, playbin's automatic sink still follows the current default.
        self.sink = Gst.ElementFactory.make('pulsesink', 'ezan-sink')
        if self.sink:
            self.playbin.set_property('audio-sink', self.sink)
        bus = self.playbin.get_bus()
        bus.add_signal_watch()
        bus.connect('message', self._message)

    def play(self, prayer, volume):
        self.stop()
        path = sound_path(prayer)
        if not path.is_file():
            raise ValueError('Download the official ezan recordings first.')
        self.playbin.set_property('uri', path.resolve().as_uri())
        self._fade_progress = 0.0
        target, seen = output_target() if self.sink else (None, 'pulsesink missing')
        if self.sink:
            self.sink.set_property('device', target[0] if target else None)
        print('Vakit ezan output: %s (%s)' % (target[0] if target else 'system default', seen),
              file=sys.stderr, flush=True)
        system = system_volume(target)
        self._system_volume = system if system and system > 0 else 1.0
        self.set_volume(volume)
        state = self.playbin.set_state(self.Gst.State.PLAYING)
        if state == self.Gst.StateChangeReturn.FAILURE:
            self.stop()
            raise RuntimeError('Audio playback could not start. Check your Ubuntu sound output.')
        self._fade_source = self.GLib.timeout_add(50, self._fade_in)

    def _fade_in(self):
        # Playback position excludes startup delays, so buffering cannot consume
        # the quiet beginning before any audio reaches the speakers.
        ready, position = self.playbin.query_position(self.Gst.Format.TIME)
        if ready:
            self._fade_progress = max(self._fade_progress, min(1.0, position / (FADE_IN_SECONDS * self.Gst.SECOND)))
            self._apply_volume()
        if self._fade_progress >= 1.0:
            self._fade_source = None
            return False
        return True

    def stop(self):
        if self._fade_source is not None:
            self.GLib.source_remove(self._fade_source)
            self._fade_source = None
        self.playbin.set_state(self.Gst.State.NULL)
        self._fade_progress = 1.0

    def set_volume(self, volume):
        self._target_volume = float(volume)
        self._apply_volume()

    def _apply_volume(self):
        # Target loudness as heard, ramping from FADE_START_LEVEL to the selected volume.
        start = min(FADE_START_LEVEL, self._target_volume)
        heard = start + (self._target_volume - start) * self._fade_progress
        # The system volume multiplies our stream, so divide it out; never amplify past
        # the recording's own level, which would clip.
        stream = min(1.0, heard / self._system_volume)
        self.gain.set_property('volume', stream ** 3)  # slider scale -> linear amplitude
        # Keep the stream itself at 100%, overriding any restored value. A late override
        # can only make ezan quieter than intended, never louder.
        self.playbin.set_property('volume', 1.0)

    def _message(self, bus, message):
        if message.type == self.Gst.MessageType.ERROR:
            error, _ = message.parse_error()
            self.stop()
            if self.on_error:
                self.on_error(str(error))
        elif message.type == self.Gst.MessageType.EOS:
            self.stop()
            if self.on_end:
                self.on_end()
