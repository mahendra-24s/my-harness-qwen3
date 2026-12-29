import ifcopenshell
import numpy as np

# Initialize IFC file
file = ifcopenshell.file()

# Define units and constants
millimeters = 1
project_unit = millimeters

# Create building and storey
building = file.createIfcBuilding()
building_storey = file.createIfcBuildingStorey()

# Add structural columns (7200 mm grid, 1500 mm offset)
columns = []
for x in range(0, 27000, 7200):
    for y in range(0, 24000, 7200):
        column = file.createIfcColumn()
        column.ObjectType = 'Structural Column'
        column.Representation = file.createIfcShapeRepresentation()
        column.Representation.RepresentationIdentifier = 'Geometry'
        column.Representation.RepresentationType = 'SolidModel'
        column.Representation.Items = [file.createIfcExtrudedAreaSolid()]
        columns.append(column)

# Add racks (A-101 equipment plan)
racks = []
for rack in [
    [1200.0, 6000.0, 2400.0],
    [3000.0, 6000.0, 2400.0],
    [5400.0, 6000.0, 2400.0],
    [1200.0, 9000.0, 2400.0],
    [3000.0, 9000.0, 2400.0],
    [5400.0, 9000.0, 2400.0]
]:
    rack_placement = file.createIfcLocalPlacement()
    rack_placement.Location = file.create_entity('IfcCartesianPoint', [float(rack[0]), float(rack[1]), 0])
    rack_entity = file.createIfcFurniture()
    rack_entity.ObjectType = 'Rack'
    rack_entity.Placement = rack_placement
    racks.append(rack_entity)

# Add sprinklers (F-101 grid)
sprinklers = []
for sprinkler in [
    [1500.0, 1500.0],
    [3000.0, 1500.0],
    [4500.0, 1500.0],
    [6000.0, 1500.0],
    [7500.0, 1500.0],
    [9000.0, 1500.0],
    [10500.0, 1500.0],
    [12000.0, 1500.0],
    [13500.0, 1500.0],
    [15000.0, 1500.0]
]:
    sprinkler_placement = file.createIfcLocalPlacement()
    sprinkler_placement.Location = file.createIfcCartesianPoint([float(sprinkler[0]), float(sprinkler[1]), 2600.0])
    sprinkler_entity = file.createIfcDistributionPort()
    sprinkler_entity.ObjectType = 'Sprinkler Head'
    sprinkler_entity.Placement = sprinkler_placement
    sprinklers.append(sprinkler_entity)

# Route services (M-101/E-101 entries)
# ... (routing logic here)

# Write IFC file
file.write('output/model.ifc')