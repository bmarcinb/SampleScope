# MPC Sample Remote Screen protocol (as implemented by SampleScope)

Notes on the MPC Sample's Remote Screen service (firmware 1.4), written down while making SampleScope work with
the author's own device for interoperability. Everything here is what `screen_bridge.py` implements.

## Transport

- TCP, port **7447**, on the MPC's USB-network address (default `192.168.155.1`).
- Every message: `type` (1 byte) · `length` (u32, little-endian) · `payload` (`length` bytes).

## Login (mutual proof of the password)

The password never crosses the wire; both sides prove they know it.

1. **Server → client, type 1** — `"RSCR"` · 4 version bytes · `server_nonce` (16 bytes).
2. The key is `K = PBKDF2-HMAC-SHA256(password, salt = "remote-screen/v1", iterations = 10000, length = 32)`.
3. **Client → server, type 2** — `client_nonce` (16 random bytes) · `HMAC-SHA256(K, "RSCR-client" ‖ server_nonce ‖ client_nonce)` (32) · `1F 01`.
4. **Server → client, type 3** — on success `01` · `HMAC-SHA256(K, "RSCR-server" ‖ server_nonce ‖ client_nonce)` (32), which the
   client checks to make sure it is talking to a real MPC. On failure `00` · length (1) · message text.

## Screen

- **Type 4, geometry** — `width` (u16) · `height` (u16) · format details (the MPC Sample is 320 × 240).
- **Type 5, frame** — `seq` (u32) · `flags` (u8) · `tile_count` (u16), then per tile:
  `x, y, w, h, format` (u16 each) · `compressed_length` (u32) · data.
  - format **1** = LZ4 block, format **2** = zstd; both decompress to `w × h × 4` bytes of **BGRA** pixels.
  - The first frame after login is one full-screen tile; later frames carry only the tiles that changed.
- **Type 6, client acknowledgement** — `seq` (u32) of each frame received.

## Keep-alive

- **Type 9, client ping** — an 8-byte timestamp, about every 2 seconds. The server echoes it as **type 10**.
  Without it the MPC closes the connection a few seconds after login.

## Other messages seen (not used by SampleScope)

- **Type 13** (client → server, e.g. `01 07`) turns on audio sharing; the server answers with **type 14** (audio format, e.g.
  44100 Hz, 2 channels) and streams **type 15** audio packets. SampleScope uses the MPC's USB audio interface instead, which
  has much lower latency.
