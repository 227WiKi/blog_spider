from dotenv import load_dotenv

from r2_client import R2Client


def main():
    load_dotenv()
    client = R2Client()
    if not client.check_bucket_access():
        return 1

    print(
        f"[OK] {client.backend_label} credentials and bucket access are valid "
        f"(bucket={client.bucket_name}, region={client.region}, prefix={client.root_folder_path!r})."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
