"""Export and publish one SMGS service to its existing Hugging Face Space."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SPACES = {
    'quiz': 'Trungnam1644/smgs-ai-quiz',
    'guide': 'Trungnam1644/smgs-ai-guide',
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('service', choices=SPACES)
    parser.add_argument('--dry-run', action='store_true', help='Export without contacting Hugging Face')
    args = parser.parse_args()
    token = os.environ.get('HF_TOKEN', '')
    if not args.dry_run and not token:
        parser.error('HF_TOKEN is missing. Configure the GitHub Actions secret.')

    with tempfile.TemporaryDirectory(prefix='smgs-hf-') as tmp:
        bundle = Path(tmp) / 'bundle'
        subprocess.run([
            sys.executable, str(ROOT / 'tools/prepare-hf-space.py'), str(bundle),
            '--sdk', 'gradio', '--service', args.service,
        ], cwd=ROOT, check=True)
        files = sorted(str(p.relative_to(bundle)) for p in bundle.rglob('*') if p.is_file())
        print(f'{args.service}: {len(files)} exported files', flush=True)
        if args.dry_run:
            print('\n'.join(files))
            return

        from huggingface_hub import HfApi
        api = HfApi(token=token)
        repo = SPACES[args.service]
        api.repo_info(repo_id=repo, repo_type='space')  # Never create a new Space.
        sha = os.environ.get('GITHUB_SHA', 'manual')[:12]
        result = api.upload_folder(
            repo_id=repo, repo_type='space', folder_path=str(bundle),
            commit_message=f'Sync SMGS {args.service} from GitHub {sha}',
        )
        print(f'Published {repo}: {result.commit_url}', flush=True)


if __name__ == '__main__':
    main()
