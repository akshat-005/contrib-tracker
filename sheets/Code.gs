/**
 * contrib-tracker -> Google Sheet bridge.
 *
 * Paste this into Extensions > Apps Script of the spreadsheet you want the tracker to write to,
 * set SECRET to the same value as SHEET_SECRET in your .env, then Deploy > New deployment >
 * Web app (Execute as: Me, Who has access: Anyone). Put the /exec URL in SHEET_WEBAPP_URL.
 *
 * The tracker rewrites every tab on each run. The "My notes" column on the Items tab is the one
 * place you can type: it is read before the rewrite and put back, matched by the Key column.
 */
const SECRET = 'PASTE-THE-SAME-SECRET-AS-IN-.env';

const STATUS_COLORS = {
  merged: '#d9ead3', approved: '#d9ead3', pr_opened: '#d9ead3',
  pr_open: '#cfe2f3', has_pr: '#cfe2f3', branch_created: '#cfe2f3', commits: '#cfe2f3',
  changes_requested: '#fce5cd', assigned: '#fff2cc', claimed: '#ead1dc', new: '#ead1dc',
  idle: '#f4cccc', closed: '#eeeeee', following: '#ffffff', pre_existing: '#eeeeee',
};

function doPost(e) {
  let body;
  try {
    body = JSON.parse(e.postData.contents);
  } catch (err) {
    return json_({ ok: false, error: 'bad JSON' });
  }
  if (body.secret !== SECRET) return json_({ ok: false, error: 'bad secret' });

  const ss = SpreadsheetApp.getActiveSpreadsheet();
  Object.keys(body.tabs).forEach(function (name) {
    const table = body.tabs[name];
    const sh = ss.getSheetByName(name) || ss.insertSheet(name);
    const header = table[0];
    const ki = header.indexOf(body.key_col);
    const ni = header.indexOf(body.notes_col);

    if (ki >= 0 && ni >= 0) {
      const notes = readNotes_(sh, body.key_col, body.notes_col);
      for (let i = 1; i < table.length; i++) {
        const kept = notes[table[i][ki]];
        if (kept) table[i][ni] = kept;
      }
    }

    sh.clearContents();
    sh.clearFormats();
    sh.getRange(1, 1, table.length, header.length).setValues(table);
    sh.setFrozenRows(1);
    sh.getRange(1, 1, 1, header.length).setFontWeight('bold').setBackground('#f3f3f3');

    const si = header.indexOf('Status');
    if (si >= 0 && table.length > 1) {
      const colors = table.slice(1).map(function (r) { return [STATUS_COLORS[r[si]] || '#ffffff']; });
      sh.getRange(2, si + 1, colors.length, 1).setBackgrounds(colors);
    }
  });
  return json_({ ok: true });
}

function readNotes_(sh, keyCol, notesCol) {
  const out = {};
  if (sh.getLastRow() < 2) return out;
  const vals = sh.getDataRange().getValues();
  const ki = vals[0].indexOf(keyCol);
  const ni = vals[0].indexOf(notesCol);
  if (ki < 0 || ni < 0) return out;
  for (let i = 1; i < vals.length; i++) {
    if (vals[i][ni]) out[vals[i][ki]] = vals[i][ni];
  }
  return out;
}

function json_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}
