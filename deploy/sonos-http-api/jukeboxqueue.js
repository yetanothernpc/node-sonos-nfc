'use strict';
// An action this jukebox adds to sonos-http-api (copied into its lib/actions folder when the
// service starts, see deploy/systemd/sonos-http-api.service). It plays a downloaded album:
//   /<room>/jukeboxqueue/<library>/<file>/<file>...
// each part URI-encoded, the library being the Jukebox share as Sonos knows it
// (x-file-cifs://<the Pi>/Jukebox) and each file one of its episodes ("Show (id)/01 Name.m4a").
// It replaces the queue with them, in that order, and plays from the first.

const LIBRARY = /^x-file-cifs:\/\/[^/]+\/[^/]+$/;
const EPISODE =
  /^[A-Za-z0-9][A-Za-z0-9 _,.'-]*\([a-z0-9]{8,15}\)\/\d{2,3} [A-Za-z0-9 _,.'-]*\.(m4a|mp3|mp4|aac)$/;

function jukeboxqueue(player, values) {
  const library = decodeURIComponent(values[0] || '').replace(/\/+$/, '');
  const files = values.slice(1).map((value) => decodeURIComponent(value));
  if (!LIBRARY.test(library)) {
    return Promise.reject(new Error(`Not a music library share: ${library}`));
  }
  if (
    !files.length ||
    !files.every((file) => EPISODE.test(file) && !file.includes('..'))
  ) {
    return Promise.reject(new Error('Not a downloaded album'));
  }
  const coordinator = player.coordinator;
  return coordinator
    .clearQueue()
    .then(() =>
      files.reduce(
        (done, file) =>
          done.then(() =>
            coordinator.addURIToQueue(
              // Sonos wants the path's spaces and so on percent-encoded
              `${library}/${file.split('/').map(encodeURIComponent).join('/')}`,
              ''
            )
          ),
        Promise.resolve()
      )
    )
    .then(() =>
      coordinator.setAVTransport(`x-rincon-queue:${coordinator.uuid}#0`)
    )
    .then(() => coordinator.play());
}

module.exports = function (api) {
  api.registerAction('jukeboxqueue', jukeboxqueue);
};
