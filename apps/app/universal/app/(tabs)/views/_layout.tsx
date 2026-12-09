import { Stack } from 'expo-router';
import { HeaderMenu, themedHeader } from '../../../components/screenHeader';

export const unstable_settings = { initialRouteName: 'index' };

export default function ViewsStackLayout() {
  return (
    <Stack
      screenOptions={{
        ...themedHeader,
        headerLeft: () => <HeaderMenu />,
        headerBackVisible: false,
        animation: 'slide_from_right',
      }}
    >
      <Stack.Screen name="index" options={{ title: 'Views' }} />
      <Stack.Screen name="[id]" options={{ title: 'View' }} />
    </Stack>
  );
}
