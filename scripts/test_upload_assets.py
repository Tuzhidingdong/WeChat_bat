import sys, os
sys.path.insert(0, os.path.abspath("."))
from pathlib import Path
from scripts.upload_assets import get_or_upload_file, upload_batch_figures

def run():
    # 1. Guoke lowcarbon
    print("\n>>> UPLOADING FOR GUOKE LOWCARBON <<<")
    cov_guoke = get_or_upload_file("guoke_lowcarbon", Path("data/covers/slot1_guoke_co2_cover.png"))
    figs_guoke_paths = [
        Path(f"data/literature_cache/10_1038_s41467-024-52074-2/pdf_extracted/figures/fig_{i}_full_pdf.png")
        for i in range(1, 6)
    ]
    figs_guoke = upload_batch_figures("guoke_lowcarbon", figs_guoke_paths)
    print("Guoke Cover:", cov_guoke)
    print("Guoke Figs:", figs_guoke)

    # 2. Research subscription (成核生长)
    print("\n>>> UPLOADING FOR RESEARCH SUBSCRIPTION <<<")
    cov_chenghue = get_or_upload_file("research_subscription", Path("data/covers/slot1_chenghue_lithium_cover.png"))
    figs_chenghue_paths = [
        Path(f"data/literature_cache/10_1038_s41467-024-47521-z/pdf_extracted/figures/fig_{i}_full_pdf.png")
        for i in range(1, 7)
    ]
    figs_chenghue = upload_batch_figures("research_subscription", figs_chenghue_paths)
    print("Chenghue Cover:", cov_chenghue)
    print("Chenghue Figs:", figs_chenghue)

if __name__ == "__main__":
    run()
