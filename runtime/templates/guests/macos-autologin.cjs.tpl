const fs = require('node:fs');
function encodePassword(password) {
    if (!Buffer.isBuffer(password) || !password.length || password.includes(0)) {
        throw Error('A nonempty generated account password is required');
    }
    // loginwindow's kcpassword format: NUL-terminated, padded, repeated XOR key.
    const key = Buffer.from([0x7d, 0x89, 0x52, 0x23, 0xd2, 0xbc, 0xdd, 0xea, 0xa3, 0xb9, 0x1f]);
    const data = Buffer.alloc(Math.ceil((password.length + 1) / 12) * 12);
    password.copy(data);
    for (let i = 0; i < data.length; i++) data[i] ^= key[i % key.length];
    return data;
}

// Run on the private package builder before product assembly.
function prepare(directory) {
    const path = require('node:path');
    const password = fs.readFileSync(path.join(directory, 'account-password'));
    try {
        fs.writeFileSync(path.join(directory, 'login-data'), encodePassword(password),
            {flag: 'wx', mode: 0o600});
    } finally {
        password.fill(0);
    }
}

if (require.main === module) prepare(process.argv[2]);
module.exports = {encodePassword, prepare};
