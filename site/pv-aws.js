/* PolitiViews on AWS: guest and editor sign-in (Amazon Cognito) and signed calls to the flag and editor
   functions. Loaded only on the AWS copies of the site; the deploy workflow puts window.PV_EDIT in the page.
   No AWS SDK: AWS Signature Version 4 is done with the browser's built-in Web Crypto. */
(function () {
  'use strict';
  var CFG = window.PV_EDIT;
  if (!CFG) return;
  var enc = new TextEncoder();

  function hex(buf) { return Array.prototype.map.call(new Uint8Array(buf), function (b) { return ('0' + b.toString(16)).slice(-2) }).join('') }
  function sha256(s) { return crypto.subtle.digest('SHA-256', typeof s === 'string' ? enc.encode(s) : s).then(hex) }
  function hmac(key, s) {
    return crypto.subtle.importKey('raw', typeof key === 'string' ? enc.encode(key) : key, { name: 'HMAC', hash: 'SHA-256' }, false, ['sign'])
      .then(function (k) { return crypto.subtle.sign('HMAC', k, enc.encode(s)) })
  }
  function uriEncode(s) { return encodeURIComponent(s).replace(/[!'()*]/g, function (c) { return '%' + c.charCodeAt(0).toString(16).toUpperCase() }) }

  /* AWS Signature Version 4. Returns the headers to send. `now` is only for tests. */
  function sign(opts) {
    var u = new URL(opts.url), method = (opts.method || 'GET').toUpperCase(), body = opts.body || '';
    var d = opts.now || new Date(), amzDate = d.toISOString().replace(/[:-]|\.\d{3}/g, ''), day = amzDate.slice(0, 8);
    var c = opts.creds, region = opts.region, service = opts.service || 'lambda';
    var headers = Object.assign({}, opts.headers || {});
    headers['x-amz-date'] = amzDate;
    if (c.sessionToken) headers['x-amz-security-token'] = c.sessionToken;
    return sha256(body).then(function (bodyHash) {
      headers['x-amz-content-sha256'] = bodyHash;
      var all = Object.assign({ host: u.host }, headers), names = Object.keys(all).map(function (k) { return k.toLowerCase() }).sort();
      var lower = {}; Object.keys(all).forEach(function (k) { lower[k.toLowerCase()] = String(all[k]).trim().replace(/\s+/g, ' ') });
      var path = u.pathname.split('/').map(function (p) { return uriEncode(decodeURIComponent(p)) }).join('/') || '/';
      var query = Array.from(u.searchParams.entries()).map(function (kv) { return [uriEncode(kv[0]), uriEncode(kv[1])] })
        .sort(function (a, b) { return a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : a[1] < b[1] ? -1 : 1 }).map(function (kv) { return kv[0] + '=' + kv[1] }).join('&');
      var canonical = [method, path, query, names.map(function (n) { return n + ':' + lower[n] + '\n' }).join(''), names.join(';'), bodyHash].join('\n');
      var scope = day + '/' + region + '/' + service + '/aws4_request';
      return sha256(canonical).then(function (ch) {
        var toSign = ['AWS4-HMAC-SHA256', amzDate, scope, ch].join('\n');
        return hmac('AWS4' + c.secretAccessKey, day).then(function (k) { return hmac(k, region) })
          .then(function (k) { return hmac(k, service) }).then(function (k) { return hmac(k, 'aws4_request') })
          .then(function (k) { return hmac(k, toSign) }).then(function (sig) {
            headers['authorization'] = 'AWS4-HMAC-SHA256 Credential=' + c.accessKeyId + '/' + scope + ', SignedHeaders=' + names.join(';') + ', Signature=' + hex(sig);
            return headers;
          });
      });
    });
  }

  function store(k, v) { try { if (v === undefined) return JSON.parse(localStorage.getItem(k) || 'null'); if (v === null) localStorage.removeItem(k); else localStorage.setItem(k, JSON.stringify(v)) } catch (e) { return null } }

  function awsJson(service, target, payload) {
    var host = service === 'idp' ? 'cognito-idp' : 'cognito-identity';
    var prefix = service === 'idp' ? 'AWSCognitoIdentityProviderService.' : 'AWSCognitoIdentityService.';
    return fetch('https://' + host + '.' + CFG.region + '.amazonaws.com/', {
      method: 'POST', headers: { 'content-type': 'application/x-amz-json-1.1', 'x-amz-target': prefix + target },
      body: JSON.stringify(payload)
    }).then(function (r) {
      return r.json().catch(function () { return {} }).then(function (j) {
        if (!r.ok) { var e = new Error(j.message || j.Message || ('AWS answered ' + r.status)); e.code = (j.__type || '').split('#').pop(); throw e }
        return j;
      });
    });
  }

  /* ---------- guests: identity pool, basic flow (the enhanced flow doesn't allow guests to call Lambda) ---------- */
  var guest = null;
  function assumeGuest(t) {
    /* The session is named after the guest's identity, so the flag function can tell guests apart (daily limits). */
    var name = 'g-' + String(t.IdentityId || '').split(':').pop().replace(/[^\w+=,.@-]/g, '').slice(0, 60);
    var form = new URLSearchParams({ Action: 'AssumeRoleWithWebIdentity', Version: '2011-06-15', RoleArn: CFG.guestRoleArn, RoleSessionName: name, WebIdentityToken: t.Token, DurationSeconds: '3600' });
    return fetch('https://sts.' + CFG.region + '.amazonaws.com/', { method: 'POST', headers: { 'content-type': 'application/x-www-form-urlencoded' }, body: form.toString() })
      .then(function (r) { return r.text().then(function (x) { if (!r.ok) throw new Error('The sign-in service answered ' + r.status); return x }) })
      .then(function (xml) {
        var doc = new DOMParser().parseFromString(xml, 'application/xml'), g = function (n) { var el = doc.getElementsByTagName(n)[0]; return el ? el.textContent : '' };
        guest = { accessKeyId: g('AccessKeyId'), secretAccessKey: g('SecretAccessKey'), sessionToken: g('SessionToken'), expires: Date.parse(g('Expiration')) || Date.now() + 3000000 };
        if (!guest.accessKeyId) throw new Error('The sign-in service gave no credentials');
        return guest;
      });
  }
  function guestCreds(retried) {
    if (guest && guest.expires - 60000 > Date.now()) return Promise.resolve(guest);
    var saved = store('pv-gid');
    var idp = saved ? Promise.resolve({ IdentityId: saved }) : awsJson('identity', 'GetId', { IdentityPoolId: CFG.identityPoolId });
    return idp.then(function (r) { store('pv-gid', r.IdentityId); return awsJson('identity', 'GetOpenIdToken', { IdentityId: r.IdentityId }) })
      .then(assumeGuest, function (e) {
        if (!retried && saved) { store('pv-gid', null); return guestCreds(true) }   /* a saved guest ID that no longer works */
        throw e;
      });
  }

  /* ---------- editors: user pool sign-in, then identity pool (enhanced flow) ---------- */
  var editor = null, session = store('pv-editor');   /* session: {email, refresh}; editor: credentials */
  var loginKey = 'cognito-idp.' + CFG.region + '.amazonaws.com/' + CFG.userPoolId;
  function credsFromIdToken(idToken) {
    var logins = {}; logins[loginKey] = idToken;
    return awsJson('identity', 'GetId', { IdentityPoolId: CFG.identityPoolId, Logins: logins })
      .then(function (r) { return awsJson('identity', 'GetCredentialsForIdentity', { IdentityId: r.IdentityId, Logins: logins }) })
      .then(function (r) {
        var c = r.Credentials;
        editor = { accessKeyId: c.AccessKeyId, secretAccessKey: c.SecretKey, sessionToken: c.SessionToken, expires: c.Expiration * 1000 };
        return editor;
      });
  }
  function finishAuth(email, res) {
    if (res.ChallengeName) return { challenge: res.ChallengeName, session: res.Session, email: email };
    var a = res.AuthenticationResult;
    session = { email: email, refresh: a.RefreshToken || (session && session.refresh) };
    store('pv-editor', session);
    return credsFromIdToken(a.IdToken).then(function () { return { ok: true } });
  }
  function signIn(email, password) {
    return awsJson('idp', 'InitiateAuth', { AuthFlow: 'USER_PASSWORD_AUTH', ClientId: CFG.clientId, AuthParameters: { USERNAME: email, PASSWORD: password } })
      .then(function (r) { return finishAuth(email, r) });
  }
  function answer(step, value) {      /* step from signIn: NEW_PASSWORD_REQUIRED or SOFTWARE_TOKEN_MFA */
    var resp = { USERNAME: step.email };
    if (step.challenge === 'NEW_PASSWORD_REQUIRED') resp.NEW_PASSWORD = value; else resp.SOFTWARE_TOKEN_MFA_CODE = value;
    return awsJson('idp', 'RespondToAuthChallenge', { ChallengeName: step.challenge, ClientId: CFG.clientId, Session: step.session, ChallengeResponses: resp })
      .then(function (r) { return finishAuth(step.email, r) });
  }
  function editorCreds() {
    if (editor && editor.expires - 60000 > Date.now()) return Promise.resolve(editor);
    if (!session || !session.refresh) return Promise.reject(Object.assign(new Error('Not signed in'), { code: 'NotSignedIn' }));
    return awsJson('idp', 'InitiateAuth', { AuthFlow: 'REFRESH_TOKEN_AUTH', ClientId: CFG.clientId, AuthParameters: { REFRESH_TOKEN: session.refresh } })
      .then(function (r) { return credsFromIdToken(r.AuthenticationResult.IdToken) })
      .catch(function (e) { if (e.code === 'NotAuthorizedException') signOut(); throw e });
  }
  function signOut() { session = null; editor = null; store('pv-editor', null) }
  function resetPassword(email) { return awsJson('idp', 'ForgotPassword', { ClientId: CFG.clientId, Username: email }) }
  function confirmReset(email, code, password) { return awsJson('idp', 'ConfirmForgotPassword', { ClientId: CFG.clientId, Username: email, ConfirmationCode: code, Password: password }) }

  /* ---------- signed calls ---------- */
  function call(base, path, method, payload, credsFn) {
    var url = base.replace(/\/$/, '') + path, body = payload ? JSON.stringify(payload) : '';
    return credsFn().then(function (c) {
      var h = payload ? { 'content-type': 'application/json' } : {};
      return sign({ url: url, method: method, body: body, creds: c, region: CFG.region, headers: h });
    }).then(function (headers) {
      return fetch(url, { method: method, headers: headers, body: payload ? body : undefined });
    }).then(function (r) {
      return r.json().catch(function () { return {} }).then(function (j) {
        if (!r.ok) { var e = new Error(j.error || ('The server answered ' + r.status)); e.status = r.status; throw e }
        return j;
      });
    });
  }

  window.PVAWS = {
    sign: sign,
    flag: function (item) { return call(CFG.flagUrl, '/flag', 'POST', item, function () { return guestCreds(false) }) },
    editor: function (method, path, payload) { return call(CFG.editorUrl, path, method, payload, editorCreds) },
    /* The admin page. Only the admin role may call it, so a 403 just means "not an admin". */
    admin: function (method, path, payload) { return CFG.adminUrl ? call(CFG.adminUrl, path, method, payload, editorCreds) : Promise.reject(Object.assign(new Error('No admin page here'), { status: 404 })) },
    hasAdmin: function () { return !!CFG.adminUrl },
    signIn: signIn, answer: answer, signOut: signOut, resetPassword: resetPassword, confirmReset: confirmReset,
    signedIn: function () { return !!(session && session.refresh) },
    email: function () { return session && session.email },
    ready: function () { return session && session.refresh ? editorCreds().then(function () { return true }, function () { return false }) : Promise.resolve(false) }
  };
})();
