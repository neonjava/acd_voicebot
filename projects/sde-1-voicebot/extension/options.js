// Stores the backend port and launch token locally (chrome.storage.local).
const $ = (id) => document.getElementById(id);
chrome.storage.local.get(['port']).then(({ port }) => {
  if (port) $('port').value = port;
});
$('save').addEventListener('click', async () => {
  const port = Number($('port').value);
  const token = $('token').value.trim();
  if (!Number.isInteger(port) || port < 1 || port > 65535 || !token) {
    $('status').textContent = 'Enter a port (1-65535) and the token.';
    return;
  }
  await chrome.storage.local.set({ port, token });
  $('token').value = '';
  $('status').textContent = 'Saved. The badge shows "on" once Jarvis accepts the connection.';
});
