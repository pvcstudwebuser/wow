/**
 * ArchiveTune Personal Audio Library provider.
 * Searches and streams files uploaded to the user's own Render-hosted library.
 * It never queries Apple Music or extracts protected subscription streams.
 */
function setting(context, key) {
  var all = context && context.settings ? context.settings : {};
  var item = all[key];
  return item && item.value != null ? String(item.value) : '';
}

function serverBase(context) {
  var raw = setting(context, 'serverUrl').trim();
  if (!raw) throw new Error('Configure the Personal Audio Library server URL in module settings.');
  raw = raw.replace(/\/+$/, '');
  if (!/^https:\/\//i.test(raw)) throw new Error('Server URL must use HTTPS.');
  return raw;
}

function apiHeaders(context) {
  var token = setting(context, 'apiToken').trim();
  if (!token) throw new Error('Configure the API token in module settings.');
  return { 'Authorization': 'Bearer ' + token, 'Accept': 'application/json' };
}

async function apiRequest(url, context) {
  var response = await fetch(url, { headers: apiHeaders(context) });
  var body = await response.text();
  var data;
  try { data = JSON.parse(body); }
  catch (_) { throw new Error('Personal Audio Library returned invalid JSON (HTTP ' + response.status + ').'); }
  if (!response.ok) {
    var detail = data && data.detail ? String(data.detail) : ('HTTP ' + response.status);
    throw new Error('Personal Audio Library: ' + detail);
  }
  return data;
}

async function searchTracks(query, limit, context) {
  var base = serverBase(context);
  var size = Math.max(1, Math.min(Number(limit) || 10, 100));
  var url = base + '/api/search?q=' + encodeURIComponent(String(query || '')) + '&limit=' + size;
  var data = await apiRequest(url, context);
  if (!data || !Array.isArray(data.tracks)) throw new Error('Personal Audio Library search response has no tracks array.');
  return data.tracks.map(function(t) {
    if (!t || t.id == null || !t.title || !Array.isArray(t.artists) || !t.artists.length) return null;
    var result = { id: String(t.id), title: String(t.title), artists: t.artists.map(String) };
    if (t.album) result.album = String(t.album);
    if (Number(t.durationMs) > 0) result.durationMs = Number(t.durationMs);
    else if (Number(t.duration) > 0) result.duration = Number(t.duration);
    return result;
  }).filter(Boolean);
}

async function getTrackStreamUrl(trackId, quality, context) {
  var base = serverBase(context);
  var selected = quality || setting(context, 'quality') || 'alac_lossless';
  var id = encodeURIComponent(String(trackId));
  var data = await apiRequest(base + '/api/resolve/' + id + '?quality=' + encodeURIComponent(String(selected)), context);
  if (!data || typeof data.url !== 'string') throw new Error('Personal Audio Library did not return a stream URL.');
  var url = /^https:\/\//i.test(data.url) ? data.url : base + (data.url.charAt(0) === '/' ? '' : '/') + data.url;
  if (!/^https:\/\//i.test(url)) throw new Error('Personal Audio Library returned a non-HTTPS stream URL.');
  return {
    url: url,
    headers: apiHeaders(context),
    mimeType: String(data.mimeType || 'application/octet-stream'),
    codecs: String(data.codecs || ''),
    bitrate: Number(data.bitrate) || 0,
    sampleRate: Number(data.sampleRate) || 0,
    contentLength: Number(data.contentLength) || 0,
    expiresInSeconds: Math.max(60, Math.min(Number(data.expiresInSeconds) || 3600, 86400)),
    variant: String(data.variant || (id + '-' + selected)),
    provider: 'Personal Audio Library'
  };
}

module.exports = { searchTracks: searchTracks, getTrackStreamUrl: getTrackStreamUrl };
