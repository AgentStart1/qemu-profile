const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {encodePassword, prepare} = require('../templates/guests/macos-autologin.cjs.tpl');

test('loginwindow credentials contain a terminated password and protect block-aligned inputs', () => {
    const key = Buffer.from([125, 137, 82, 35, 210, 188, 221, 234, 163, 185, 31]);
    for (const text of ['fixture', 'abcdefghijkl', 'a'.repeat(32)]) {
        const password = Buffer.from(text);
        const encoded = encodePassword(password);
        assert.equal(encoded.length % 12, 0);
        assert.ok(encoded.length > password.length);
        const decoded = Buffer.from(encoded.map((byte, i) => byte ^ key[i % key.length]));
        assert.equal(decoded.subarray(0, password.length).toString(), text);
        assert.ok(decoded.subarray(password.length).every(byte => byte === 0));
    }
});

test('invalid credentials are rejected without returning encoded state', () => {
    assert.throws(() => encodePassword(Buffer.alloc(0)), /nonempty/);
    assert.throws(() => encodePassword(Buffer.from('fixture\0trailing')), /nonempty/);
});

test('preparation writes only the private login file and refuses to replace it', t => {
    const dir = fs.mkdtempSync(path.join(require('node:os').tmpdir(), 'macos-login-'));
    t.after(() => fs.rmSync(dir, {recursive: true, force: true}));
    const data = Buffer.from('test-fixture');
    fs.writeFileSync(path.join(dir, 'account-password'), data);
    prepare(dir);
    const file = path.join(dir, 'login-data');
    assert.deepEqual(fs.readFileSync(file), encodePassword(data));
    if (process.platform !== 'win32') assert.equal(fs.statSync(file).mode & 0o777, 0o600);
    assert.throws(() => prepare(dir), {code: 'EEXIST'});
});
