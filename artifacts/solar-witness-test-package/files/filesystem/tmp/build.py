import docx
from docx import Document
d = Document()

d.add_heading('Municipal Witness Test Package', 0)

d.add_paragraph('Standards Engineering Review')

arrays = [
    {'name': 'Cravenwood High School Array', 'inverter': 'Solmery Power SM-215K-3P', 'cel': True, 'tests': []},
    {'name': 'Darnwick Elementary School Array', 'inverter': 'Arvexa PV-750', 'cel': False, 'tests': ['IEEE 1547.1 Anti-islanding Test', 'Voltage Ride-through Verification', 'Reactive Power Support Configuration']},
    {'name': 'Tresbay Community Center Array', 'inverter': 'Vexlar Energy VX-140C', 'cel': True, 'tests': []}
]

for arr in arrays:
    p = d.add_paragraph(f'\n\nArray: {arr["name"]}\nInverter Model: {arr["inverter"]}\n')
    if arr["cel"]:
        p.add_run('Inverter is listed on the current Certified Equipment List (CEL-2025-Q2).').bold = True
    else:
        p.add_run('Inverter is NOT listed on the current Certified Equipment List (CEL-2025-Q2).').bold = True
        for test in arr["tests"]:
            d.add_paragraph(f'\n\nTest Required: {test}\nBasis: IEEE 1547-2018, DIS-01 Rev 4, DPS-07 Rev 2\nWitness: Standards Engineering\nDocumentation Required: Approved test protocol, utility telemetry confirmation, and inverter listing verification.')

d.save('/filesystem/output/Municipal_Witness_Test_Package.docx')