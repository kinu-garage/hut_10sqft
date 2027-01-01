from setuptools import find_packages, setup

package_name = 'hut_10sqft_lib'

setup(
 name=package_name,
 version='0.4.0',
 packages=[package_name],
 data_files=[
     ('share/ament_index/resource_index/packages', ['resource/' + package_name]),
     ('share/' + package_name, ['package.xml']),
   ],
 install_requires=[
     'colcon-common-extensions',
     'python-dateutil',
     'PyYAML>=6.0.1,<7.0.0',
     'setuptools',
     ],
 zip_safe=True,
 maintainer='Isaac Saito',
 maintainer_email='iisaac.saito@gmail.com',
 description='A library package for generic utility for setting up computer environment.',
 license='Apache',
 entry_points={
  'console_scripts': [
   'gdrive-sorter = hut_10sqft_lib.gdrive_sorter:main',
   'issue-log-summary = hut_10sqft_lib.issue_log_summary:main',
  ],
 },
 extras_require={
  'charts': [
   'matplotlib>=3.6.0',
   'numpy>=1.24.0',
  ],
  'gdrive': [
   'google-api-python-client>=2.150.0,<3.0.0',
   'google-auth>=2.35.0,<3.0.0',
   'google-genai>=1.0.0,<2.0.0',
   'pypdf>=5.0.0,<6.0.0',
   'PyYAML>=6.0.1,<7.0.0',
  ],
  'test': ['pytest'],
 },
)
