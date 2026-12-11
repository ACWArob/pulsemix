const form = document.querySelector('#mix');
const input = document.querySelector('#message');
const activity = document.querySelector('#activity');
const platform = document.querySelector('#platform');
const status = document.querySelector('#status');
const send = document.querySelector('#send');
const voice = document.querySelector('#voice');

const savedPlatform = localStorage.getItem('pulsemix-platform');
if ([...platform.options].some(option => option.value === savedPlatform)) {
  platform.value = savedPlatform;
}
platform.addEventListener('change', () => localStorage.setItem('pulsemix-platform', platform.value));

const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
if (SpeechRecognition) {
  voice.hidden = false;
  const speech = new SpeechRecognition();
  speech.lang = document.documentElement.lang;
  speech.onresult = event => {
    input.value = event.results[0][0].transcript.slice(0, input.maxLength);
    input.focus();
  };
  speech.onerror = () => { status.textContent = 'Mic unavailable. Try your keyboard’s dictation.'; };
  speech.onend = () => { voice.disabled = false; };
  voice.addEventListener('click', () => {
    try {
      speech.start();
      voice.disabled = true;
      status.textContent = 'Listening…';
    } catch {
      status.textContent = 'Mic unavailable. Try your keyboard’s dictation.';
    }
  });
  speech.addEventListener('end', () => {
    if (status.textContent === 'Listening…') status.textContent = '';
  });
}

form.addEventListener('submit', async event => {
  event.preventDefault();
  if (send.disabled) return;
  const fields = new FormData(form);
  const message = input.value.trim();
  const vibe = fields.get('vibe');
  const style = fields.get('style');
  const request = message || activity.selectedOptions[0].textContent;
  send.disabled = true;
  status.textContent = 'Building your mix…';
  try {
    const response = await fetch('/api/mix', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message, activity: activity.value, vibe, style, platform: platform.value }),
    });
    const result = await response.json();
    if (!response.ok) {
      status.textContent = result.error;
      return;
    }
    const turn = document.querySelector('#turn').content.cloneNode(true);
    turn.querySelector('.request').textContent = request;
    turn.querySelector('.reply').textContent = result.reply;
    turn.querySelector('.body-note').textContent = result.adjustment;
    const open = turn.querySelector('.open');
    if (result.playlistUrl) {
      // A mode/style pair is refreshed in place. Old turns must not link to the new mix.
      for (const link of document.querySelectorAll('#chat .open')) {
        if (link.href === result.playlistUrl) link.hidden = true;
      }
      open.href = result.playlistUrl;
      open.hidden = false;
    }
    const tracks = turn.querySelector('.tracks');
    tracks.hidden = !result.tracks.length;
    for (const track of result.tracks) {
      const item = document.createElement('li');
      const title = `${track.artist} — ${track.title}`;
      if (track.url) {
        const link = document.createElement('a');
        link.href = track.url;
        link.target = '_blank';
        link.rel = 'noopener';
        link.textContent = title;
        item.append(link);
      } else {
        item.textContent = title;
      }
      tracks.querySelector('ol').append(item);
    }
    document.querySelector('#chat').prepend(turn);
    if (input.value.trim() === message) input.value = '';
    status.textContent = 'Mix ready.';
  } catch {
    status.textContent = 'PulseMix could not reach the host. Try again.';
  } finally {
    send.disabled = false;
  }
});
