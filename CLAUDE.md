<!-- BEGIN:codex-review -->
## Review kode dengan Codex

Berlaku untuk setiap perubahan kode di repo ini (bukan pertanyaan atau dokumen saja).

1. Perubahan besar (fitur baru, skema/migrasi, auth, banyak file): review rencana dulu dengan skill `scaffold:codex-review` (mode plan).
2. Setelah implementasi jalankan pemeriksaan repo: `yarn lint`; `yarn typecheck`; `yarn test`; `python -m pytest`.
3. Review dengan `scaffold:codex-review` (mode diff), maksimal 3 putaran. Temuan Codex diverifikasi dulu ke kode sebelum diperbaiki; yang ditolak ditulis alasannya.
4. Commit/push/deploy hanya atas persetujuan.

Kriteria review tambahan: tidak ada secret/kredensial di kode atau log, tidak mengubah file `.env`, validasi input di batas API, tidak ada perubahan perilaku tanpa test bila repo punya test.
- Migrasi Prisma baru: tampilkan isi SQL-nya di laporan; jangan menjalankannya ke staging/production tanpa izin.
<!-- END:codex-review -->
