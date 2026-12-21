"""Public keys that sign Pro releases (made offline by the maintainer).

Safe to ship: they can only check a signature, not make one. The private halves stay
offline with the owner. "backup" is a second key made at the same time and stored apart:
if "primary" is ever compromised, releases are signed with "backup" and the next core
drops "primary".
"""

E = 65537
RELEASE_KEYS = {
    "primary": int(
        "8b11734723fdb4076d917d21062c371a14ef20bf4712a0f3fb7d1007db5829adfa4adfa73f6b"
        "17840b4b37a736ce76f412cba14f0fbc414ab454c78bdf3dc0e7e9d9baa10fb53dbad547823a"
        "d85330d9bfc9ad26890bf1b9c6c9caf7458d376f81e4395fb8a2c8c2f1f639603859947b5422"
        "888bc0558a5102d4470963ad684353f83c4804e2c3c4d88581886851f42e13f36adc03850832"
        "b45f7d70368b9670106e0864d4dd83300b618e03a1a9b64159504602f7d77577b74f337d95dd"
        "b88beabd6b3f5dc9034a5fa09866f37c8fda8049be117769d3b22edf31f39cba8a12d24e26b6"
        "c3ae4623543fd296f726b8aa25c52f72be9ada4062bd62e9ded1a31e80f59f18fb14a027b455"
        "948bee53fbb688f5e87717771115e59d85a4f99fef26239f5a3cc6d5fbd1f2c0edb1a6a4af5f"
        "53caff9e16314fac860f8c5acbeebaa49b50dac003c34707294e0db9e78b87d74d4efbade1e6"
        "0e951ca4e0439acc63e39ee75bc7890f1888d5436cbd95d4673ae87b85d5f36745d6110d1292"
        "ddee4ae5", 16),
    "backup": int(
        "ea821debc11012f572ef69f2b781f90c9f2b937eb5b51ecd2079855442a3ffb3c00b55d7a482"
        "69a3467a8f05364141f8f955d124cabd4729ed1c3a0d019aca6b633e645b3cba18529a50567a"
        "a75859ef98a916d631d193b7d68bc3f210854853a3ef0c3f8896faf02a1339e03568baa48ff9"
        "c9bda6739bd59224c8f252cb68f7d45db63b5fb640aca72675c492ca7439daec19dafd1f71c6"
        "f478224ceed7716a3a5ea49a353e46dec8dc722fa0ed00dff58f6792d2fa764189ec7d481172"
        "38c8510f1384a6f99878cd7284fde9b4b58b01c1cac0e7121c4e54d68cd1f0213f3ea5b2efa3"
        "e51d6c0f3413eacab7a02bb93aac3fb058aa67fbf46ad962edd73b133045dde1136d3c592029"
        "b5a7eb31ecd2ccd3a690eab1255e12584d08e61a5fca3fb058142300c7c3568b057605940251"
        "255debd54c83a39bcbf78d086ff47f60f6bf19aa99e9f477e637ea2304d619274983000fc02f"
        "055ff373a0820d1647b63c99c112a76cdd608557087be38bb30a0d126abf363cc94cfb2e4341"
        "fd41debb", 16),
}
