// Content-script glue: the background worker sends one action at a time.
(function (root) {
  if (!root.chrome || !root.chrome.runtime || !root.chrome.runtime.onMessage) return;
  root.chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
    if (!msg || msg.type !== 'jarvis-action') return false;
    const { actions, thread } = root.JarvisExt;
    if (msg.action === null) {
      thread.setActive(document, false); // task finished
      reply({ ok: true });
      return false;
    }
    reply(actions.perform(msg.action, document, window, msg.tabId));
    return false;
  });
})(globalThis);
