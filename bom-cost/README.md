# bom-cost

Type: component

Pick products in a browser page and get an Excel workbook with their parts, unit costs and the cost roll-up as formulas.

## Run

- Windows zip: extract `bom-cost-excel-win64.zip` (release tag `bom-cost-excel-vX.Y.Z`) and double-click `bom-cost-excel\start.bat`. Import the four tables with the button at the top right, search for products, and write the workbook. Data is stored in `bom-cost-excel\data\bom-cost.sqlite`.
- Without the page: drop a list of product codes (.txt, .csv or .xlsx, first column) onto `bom-cost-excel\excel.bat`.
- Python 3.12: `python -m bomexcel.app --db bom-cost.sqlite` in `excel/`. Reading and writing .xlsx needs openpyxl (`python -m pip install -r requirements.txt`).
- Build the zip: `python3 excel/make_zip.py --cache <folder with the embeddable Python zip and wheels>` → `excel/dist/bom-cost-excel-win64.zip`
