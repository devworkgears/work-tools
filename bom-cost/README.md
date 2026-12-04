# bom-cost

Type: component

Roll up product cost from a bill of materials and per-part costs; try part swaps, tooling cost allocation and cost-version comparison in a browser UI.

## Run

- Windows zip: extract `bom-cost-win64.zip` and double-click `bom-cost\start.bat`. The UI opens in the browser and the console window is minimized; close that window to stop. Data is stored in `bom-cost\data\bom-cost.sqlite`.
- Cost sheet without a study: on the first screen, pick products with the product search behind the cost-sheet button. Or drop a list of product codes (.txt, .csv or .xlsx, first column) onto `bom-cost\excel.bat`. It writes an Excel workbook with the parts, unit costs and the roll-up as formulas, using the BOM imported in the UI. With Python: `python -m bomcost.sheet --db bom-cost.sqlite codes.txt`.
- Python 3.12: `python -m bomcost.app --db bom-cost.sqlite` in this folder. Reading .xlsx needs openpyxl (`python -m pip install -r requirements.txt`).
- Build the zip: `python3 build_dist.py --cache <folder with the embeddable Python zip and wheels>` → `dist/bom-cost-win64.zip`
