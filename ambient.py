#!/usr/bin/python3
import pandas as pd
import matplotlib.pyplot as plt

# Load the sorted data
df = pd.read_csv('sorted_photometer_data.csv')

# Categorize data based on user observations:
# "starts with 1" -> Covered Signal
# "does not start with 1" -> Ambient Light Signal
def categorize(v):
    v_str = str(v)
    if v_str.startswith('1'):
        return 'Covered Signal'
    else:
        return 'Ambient Light Signal'

df['State'] = df['Voltage'].apply(categorize)

# Set up the plot
plt.figure(figsize=(12, 7))

# Define colors and markers for the two states
# Keys are updated to match the strings in the categorize function
states = {
    'Covered Signal': ('#2ca02c', 'o'), 
    'Ambient Light Signal': ('#d62728', 's')
}

# Plot each state
for state, (color, marker) in states.items():
    subset = df[df['State'] == state]
    if not subset.empty:
        plt.scatter(subset['Voltage'], subset['Current (in nanoAmps)'],
                    label=state, color=color, marker=marker,
                    s=100, alpha=0.8, edgecolors='black', zorder=3)

# Add a vertical dotted line at the 2.0V boundary
plt.axvline(x=2.0, color='black', linestyle=':', linewidth=2, label='Ambient Boundary')

# Set current axis to logarithmic
plt.yscale('log')

# Labeling - wording kept exactly as provided
plt.title('SPICA Validation: Covered vs. Ambient Sensitivity', fontsize=18, fontweight='bold')
plt.xlabel('Measured Voltage (V)', fontsize=14)
plt.ylabel('Current (nA) [Log Scale]', fontsize=14)

# Add text annotations for the regions - wording and typos kept as provided
plt.text(1.7, 10, 'Signal Region\n(Diode Covered)', fontsize=12, color='#2ca02c', fontweight='bold', ha='center')
plt.text(2.05, 10, 'Ambient Reigon\n(Room Light)', fontsize=12, color='#d62728', fontweight='bold', ha='left')

plt.legend(loc='upper left', frameon=True, shadow=True)
plt.grid(True, which="both", linestyle="--", alpha=0.5)
plt.tight_layout()

# Save and show
plt.savefig('voltage_vs_log_current_final.png')
plt.show()